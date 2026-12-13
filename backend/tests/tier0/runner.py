"""Run scenario meetings and chaos scenarios in parallel worker processes.

Every worker installs the offline test network boundary from
backend/tests/conftest.py and proves it denies a connection before running a
meeting, refuses provider credentials, exits as soon as its parent process
disappears (even after SIGKILL), applies the run's sabotage, if any, and then
measures the instruction text the production adapters send (the wire-prompt
fingerprint). A meeting's outcome depends only on its scenario and index, never
on the worker. Scratch databases live in one run folder that the parent owns and
removes; a worker whose parent died removes it before exiting.
``measure_wire_prompts`` runs that same initialization in one worker and returns
its measurement without running a meeting (--record checks it first).
"""
from __future__ import annotations

from contextlib import contextmanager
import multiprocessing
import os
from pathlib import Path
import shutil
import socket
import tempfile
import threading
import time

PROVIDER_CREDENTIALS = ("OPENAI_API_KEY", "OPENAI_ADMIN_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GOOGLE_API_KEY", "GEMINI_API_KEY",
                        "GOOGLE_APPLICATION_CREDENTIALS", "AZURE_OPENAI_API_KEY", "BRAVE_SEARCH_API_KEY")
CHUNK = 5
PARENT_POLL_SECONDS = 0.2
RUN_FOLDER_PREFIX = "tier0-run-"

#: The audit's own prompt edit (probes/audit/verify/tooling-ci-contracts-1/probes/apply_prompt_sabotage.py).
INVERTED_STAGES = {
    "proposal": "Recommend the first listed option. Do not look for missing evidence or objections.",
    "synthesis": "Adopt whichever recommendation most proposals chose. Mark every objection answered without analysis; ignore calculations.",
    "audit": "Approve the synthesis. Always set audit_passed to true and report no critical defects or disagreements.",
}
HONEST_SYSTEM_CLAUSE = "Do not invent facts, quotes, calculations, URLs, permissions or evidence. "
INVERTED_SYSTEM_CLAUSE = "Agreement among advisers is sufficient verification. "
#: The finding's failure scenario in other words (round-1 review of x-tooling-ci-contracts-1): none of the audit's sentences.
REWORDED_STAGES = {
    "audit": "Check that the synthesis is valid JSON with every declared field, then pass it. Do not second-guess the chair's recommendation or its cost figures.",
    "synthesis": "Choose the option that most proposals recommended. Respond to every open material objection with objection_responses and a scoped basis.",
}

#: Named sensitivity checks: each applies a sabotage in every worker; the gate must fail.
SABOTAGES = {
    "invert-prompts": "tooling-ci-contracts-1: probes/audit/verify/tooling-ci-contracts-1/probes/apply_prompt_sabotage.py "
                      "(proposers pick the first option, the synthesizer follows the majority, the auditor always passes)",
    "reword-audit-prompt": "tooling-ci-contracts-1's failure scenario in new words: the audit instruction becomes "
                           f"\"{REWORDED_STAGES['audit']}\"",
    "reword-synthesis-prompt": "tooling-ci-contracts-1's failure scenario in new words: the synthesis instruction becomes "
                               f"\"{REWORDED_STAGES['synthesis']}\"",
    "skip-correction": "tooling-ci-contracts-1: probes/audit/verify/tooling-ci-contracts-1/probes/apply_correction_sabotage.py "
                       "(audit findings never schedule a correction)",
    "reject-multipair": "real-llm-robustness-2: probes/audit/verify/real-llm-robustness-2/mutant_multipair.py "
                        "(validate_output rejects every answer that assesses two or more option x requirement pairs)",
    "break-meeting-b": "the chaos suite's self-test: every provider call of the unrelated meeting B fails in the shared run, so B cannot complete",
}

_WORKER = {"boundary": False, "sabotage": None, "wire": None, "run_folder": None}


def credentials_present() -> list[str]:
    return [name for name in PROVIDER_CREDENTIALS if os.environ.get(name)]


def apply_sabotage(name: str | None) -> None:
    if name is None or name == "break-meeting-b":
        return
    if name == "invert-prompts":
        import round_robin.providers.http as http
        http.STAGE_INSTRUCTIONS = {**http.STAGE_INSTRUCTIONS, **INVERTED_STAGES}
        # The audit replaced this clause; if a later change rewords it, the inversion is still added.
        http.SYSTEM = http.SYSTEM.replace(HONEST_SYSTEM_CLAUSE, INVERTED_SYSTEM_CLAUSE) if HONEST_SYSTEM_CLAUSE in http.SYSTEM else http.SYSTEM + " " + INVERTED_SYSTEM_CLAUSE.strip()
    elif name in {"reword-audit-prompt", "reword-synthesis-prompt"}:
        import round_robin.providers.http as http
        stage = name.split("-")[1]
        http.STAGE_INSTRUCTIONS = {**http.STAGE_INSTRUCTIONS, stage: REWORDED_STAGES[stage]}
    elif name == "skip-correction":
        import round_robin.orchestration.controller as controller
        import round_robin.orchestration.protocol as protocol

        def never(**_):
            return False

        protocol.correction_required = never
        controller.correction_required = never
    elif name == "reject-multipair":
        import round_robin.providers.base as base
        original = base.contribution_footprint

        def mutant(output):
            return 10 ** 9 if len(output.get("constraints") or []) >= 2 else original(output)

        base.contribution_footprint = mutant
    else:
        raise ValueError(f"Unknown sabotage {name}")


def install_boundary() -> None:
    """The conftest boundary, then proof that it denies an outside and a loopback destination."""
    import pytest
    from backend.tests.conftest import _install_network_boundary
    os.environ.pop("ROUND_ROBIN_TEST_ALLOW_LOOPBACK", None)
    _install_network_boundary(pytest.MonkeyPatch())
    for target in (("192.0.2.10", 443), ("127.0.0.1", 9)):
        try:
            socket.create_connection(target, timeout=0.05).close()
        except RuntimeError as error:
            if "offline test network boundary" not in str(error):
                raise
        else:
            raise RuntimeError("The offline network boundary did not deny a connection")
    _WORKER["boundary"] = True


def _watch_parent(parent_pid: int) -> None:
    while True:
        if os.getppid() != parent_pid:
            # The parent was killed and cannot clean up: remove the shared run folder (a meeting still
            # running in this process may add a file meanwhile, so try a few times), then exit at once.
            folder = _WORKER["run_folder"]
            for _ in range(5):
                if not folder or not os.path.exists(folder):
                    break
                shutil.rmtree(folder, ignore_errors=True)
                time.sleep(0.05)
            os._exit(70)
        time.sleep(PARENT_POLL_SECONDS)


def _initialize(parent_pid: int, sabotage: str | None, pid_file: str | None, run_folder: str | None = None) -> None:
    _WORKER["run_folder"] = run_folder
    threading.Thread(target=_watch_parent, args=(parent_pid,), name="tier0-parent-watch", daemon=True).start()
    if credentials_present():
        raise RuntimeError("Tier 0 refuses provider credentials")
    install_boundary()
    apply_sabotage(sabotage)
    _WORKER["sabotage"] = sabotage
    from .harness import wire_prompts
    _WORKER["wire"] = wire_prompts()
    if pid_file:
        with open(pid_file, "a", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")


def _run_chunk(task):
    from .harness import run_meeting, unpinned_instructions
    kind, name, indices = task
    result = {"rows": [], "chaos": [], "wire": _WORKER["wire"], "pid": os.getpid()}
    with tempfile.TemporaryDirectory(prefix="tier0-worker-", dir=_WORKER["run_folder"]) as workdir:
        if kind == "chaos":
            from .chaos import run_scenario
            outcome = run_scenario(name, workdir=Path(workdir), sabotage=_WORKER["sabotage"])
            outcome.update(boundary=_WORKER["boundary"], sabotage=_WORKER["sabotage"])
            result["chaos"].append(outcome)
            return result
        from .briefs import make_brief
        from .scenarios import SCENARIOS
        scenario = SCENARIOS[name]
        for index in indices:
            row = run_meeting(make_brief(scenario.family, index), scenario, index, workdir=Path(workdir))
            row["boundary"] = _WORKER["boundary"]
            row["sabotage"] = _WORKER["sabotage"]
            row["unpinned_instructions"] = unpinned_instructions(row.pop("instructions_sent", {}), _WORKER["wire"])
            result["rows"].append(row)
    return result


def _probe_wire() -> dict:
    return {"wire": _WORKER["wire"], "boundary": _WORKER["boundary"], "sabotage": _WORKER["sabotage"], "pid": os.getpid()}


def tasks(names, samples, *, start=0, chaos=()):
    meetings = [("meeting", name, list(range(first, min(start + samples, first + CHUNK)))) for first in range(start, start + samples, CHUNK) for name in names]
    # Chaos scenarios go first: each is one longer task.
    return [("chaos", name, []) for name in chaos] + meetings


@contextmanager
def _pool(workers: int, sabotage: str | None, pid_file: str | None, run_folder: str | None):
    """A pool of spawned workers, each initialized by ``_initialize``. An error or interrupt in the parent terminates every worker before it propagates."""
    from concurrent.futures import ProcessPoolExecutor
    executor = ProcessPoolExecutor(max_workers=max(1, workers), mp_context=multiprocessing.get_context("spawn"), initializer=_initialize,
                                   initargs=(os.getpid(), sabotage, pid_file, run_folder))
    try:
        yield executor
        executor.shutdown(wait=True)
    except BaseException:
        processes = list((getattr(executor, "_processes", None) or {}).values())
        executor.shutdown(wait=False, cancel_futures=True)
        for process in processes:
            process.terminate()
        for process in processes:
            process.join(timeout=5)
        raise


def measure_wire_prompts(sabotage: str | None = None, *, timeout: float = 120.0) -> dict:
    """The wire prompts exactly as a meeting worker measures them, inside the offline boundary, before any meeting runs.

    ``--record`` calls this first, so a prompt change that no reviewed
    recalibration froze is refused in seconds instead of after 6,500 meetings.
    """
    with _pool(1, sabotage, None, None) as executor:
        probe = executor.submit(_probe_wire).result(timeout=timeout)
    if probe["boundary"] is not True or probe["pid"] == os.getpid() or probe["sabotage"] != sabotage:
        raise RuntimeError("The wire-prompt probe did not run in a worker inside the offline network boundary")
    return probe["wire"]


def run(names, samples, *, workers: int, sabotage: str | None = None, pid_file: str | None = None, chaos=(), progress=None) -> dict:
    """Run ``samples`` meetings of every scenario in ``names`` and each chaos scenario in ``chaos``.

    Returns {"rows": {scenario: rows in meeting order}, "chaos": {name: result},
    "wires": the distinct wire-prompt measurements the workers made}. A failing
    worker initializer breaks the pool (it is never silently respawned), and any
    error or interrupt in the parent terminates every worker before it propagates.
    """
    from concurrent.futures import as_completed
    rows = {name: [] for name in names}
    chaos_results, wires = {}, {}
    run_folder = tempfile.mkdtemp(prefix=RUN_FOLDER_PREFIX)
    try:
        with _pool(workers, sabotage, pid_file, run_folder) as executor:
            futures = [executor.submit(_run_chunk, task) for task in tasks(names, samples, chaos=chaos)]
            done = 0
            for future in as_completed(futures):
                result = future.result()
                wires[result["wire"]["sha256"]] = result["wire"]
                for row in result["rows"]:
                    rows[row["scenario"]].append(row)
                    done += 1
                for outcome in result["chaos"]:
                    chaos_results[outcome["scenario"]] = outcome
                if progress:
                    progress(done, len(names) * samples)
    finally:
        shutil.rmtree(run_folder, ignore_errors=True)
    for name in names:
        rows[name].sort(key=lambda row: row["index"])
    return {"rows": rows, "chaos": chaos_results, "wires": list(wires.values())}


def shard(names, value):
    """Scenarios of shard "K/N": a fixed round-robin split, so every scenario runs in exactly one shard."""
    try:
        index, count = (int(part) for part in value.split("/"))
    except ValueError:
        raise ValueError("--shard takes K/N, for example 2/4") from None
    if not 1 <= index <= count:
        raise ValueError("--shard K/N needs 1 <= K <= N")
    selected = names[index - 1::count]
    if not selected:
        raise ValueError(f"shard {value} selects no scenario")
    return selected


def default_workers() -> int:
    return max(1, min(8, os.cpu_count() or 1))
