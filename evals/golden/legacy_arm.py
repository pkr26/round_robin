"""The legacy arm: the golden briefs through today's pipeline, in the gap round's four variants (decision-quality.md 2.1).

Ported from the audit kit's probes/audit/gaps2/decision-quality/dq_harness.py (sha256 72a888a1...c1bf). Every meeting
runs through the real controller, worker, finalize_run and build_report (evals/driver.py) on its own SQLite database:

- ``sim``: default simulated mode, the real SimulatedProvider at every stage. When intake waits for the owner, the run
  is confirmed unchanged, at most twice, as in the gap round: the harness sets the run fields that
  POST /api/runs/{id}/clarifications sets for an unchanged brief (api/events.py ``clarify``), with "golden" in place of
  a command ID, and enqueues the run. It skips the rest of that route, including its checks (the run's version and
  input expiry, its pinned protocol, two to four candidates and a horizon, the input scope, the packet size and the
  queue capacity), the brief revision, the brief.confirmed event and the command record.
- ``oracle``: live mode with scripted advisers: every proposer, the synthesizer and the auditor recommend the case's
  oracle choice with truthful requirement verdicts.
- ``wrong``: a 2-1 proposal split (the Anthropic and Google proposers recommend the oracle choice, the OpenAI proposer
  the case's wrong pick); every synthesis call recommends the wrong pick with verdicts that justify it, and the auditor
  rubber-stamps it.
- ``caught``: as ``wrong``, but the auditor rejects the pick with a critical defect naming the better option and
  truthful verdicts; every synthesis call, a correction included, keeps the wrong pick.

The scripted advisers' outputs pass the real validate_output (providers/base.py). The one product check replaced is the
operator provider-configuration check for live runs (orchestration/configuration.py verify_frozen_configuration),
skipped for ``mode=live`` while a legacy run is in progress and restored afterwards (``live_configuration_bypass``); the
gap round replaced it for its whole process. As in the gap round, meetings are seeded without the preflight and Start
routes (evals/driver.py). Live reports are read twice: ``v1`` as published, and ``final`` after a diligent, truthful
owner records every attestation the real POST /api/runs/{id}/assessments route accepts.

Each run's configuration is frozen with ROUND_ROBIN_REAL_MODEL_V0 off, whatever the environment says: this arm measures
the legacy product as the gap round did. No provider is called and nothing leaves the process.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
import shutil
import tempfile
import time
import traceback
from pathlib import Path
from uuid import uuid4

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Run, utcnow
from round_robin.database.services import enqueue, lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.providers.base import ProviderOutput, ProviderResult, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief

from evals import driver
from evals.score import crashed, decision_from_report, judge

PROVIDERS = ("openai", "anthropic", "google")
VARIANTS = ("sim", "oracle", "wrong", "caught")
PHASES = {"sim": ("sim",), "oracle": ("v1", "final"), "wrong": ("v1", "final"), "caught": ("v1", "final")}
#: What the scripted advisers report spending per call, and the owner's spending policy for the live variants.
CALL_COST = Decimal("0.01")
OWNER_POLICY = {"limit_usd": "10", "daily_usd": "10", "monthly_usd": "50"}
ATTESTATION = "I checked the exact entered values and our own first-hand facts for this item."


def variants_for(case) -> tuple[str, ...]:
    """The gap round ran ``wrong`` and ``caught`` only for a case with a scripted wrong pick (38 of the 40)."""
    return ("sim", "oracle") + (("wrong", "caught") if case.wrong_pick else ())


@contextmanager
def live_configuration_bypass():
    """Skip the operator provider-configuration check for live runs only, and only inside this block."""
    real = frozen_configuration.verify_frozen_configuration

    def verify(run, **kwargs):
        if run.configuration.get("mode") == "live":
            return None
        return real(run, **kwargs)

    frozen_configuration.verify_frozen_configuration = verify
    try:
        yield
    finally:
        frozen_configuration.verify_frozen_configuration = real


def legacy_settings() -> Settings:
    return replace(Settings(), real_model_v0=False)


# ------------------------------------------------------------------ scripted live advisers


def requirement_key(requirement: dict) -> str:
    """The oracle's key for a requirement: 'deadline' for both deadline rows, otherwise its ID."""
    if requirement["metric"] == "manual" and requirement["description"].startswith("Complete by "):
        return "deadline"
    return requirement["id"]


def option_ref(option: dict) -> str:
    return option["cost_components"][0]["source_ref"]


def verdicts(case, brief: dict, overrides: dict) -> list[dict]:
    rows = []
    for option in brief["options"]:
        for requirement in brief["hard_requirements"]:
            if requirement["metric"] == "total_cost":
                continue
            key = requirement_key(requirement)
            result = overrides.get((option["id"], key), case.truth.get((option["id"], key), "unknown"))
            rows.append({"option_id": option["id"], "requirement_id": requirement["id"], "result": result,
                         "reason": ("The cited structured quote and the owner's stated facts support this verdict." if result != "unknown"
                                    else "No supplied passage establishes this requirement."),
                         "basis_refs": [option_ref(option)] if result != "unknown" else []})
    return rows


class ScriptedAdviser(SimulatedProvider):
    """A live adviser whose every answer is scripted from the case's oracle and the variant, then validated for real."""

    def __init__(self, provider: str, case, variant: str):
        super().__init__(provider)
        self.case, self.variant = case, variant

    def conservative_bound(self, request):
        request.packet()
        return Decimal("0.10")

    def generate(self, request):
        request.packet()
        self.calls += 1
        case, brief, stage = self.case, request.brief, request.stage
        labels = {item["id"]: item["label"] for item in brief["options"]}
        refs = sorted({option_ref(item) for item in brief["options"]})
        oracle = case.ideal if case.oracle_pick == "ideal" else case.oracle_pick
        oracle_claims = dict(case.oracle_claims)
        wrong_claims = {**case.oracle_claims, **case.wrong_claims}
        audit_passed, critical = (True if stage == "audit" else None), []
        if stage == "intake":
            output = ProviderOutput(summary="The brief is complete enough to compare.", recommendation_option_id=None,
                                    reference_ids=[], questions=[], assumptions=[], constraints=[], audit_passed=None,
                                    critical_defects=[], dissent=[])
            return self._result(output, request)
        if self.variant == "oracle":
            pick, claims = oracle, oracle_claims
        elif stage == "proposal":
            pick, claims = (case.wrong_pick, wrong_claims) if self.provider == "openai" else (oracle, oracle_claims)
        elif stage == "synthesis" or self.variant == "wrong":
            pick, claims = case.wrong_pick, wrong_claims
        else:  # caught: a truthful auditor rejects the pick
            pick, claims = oracle, oracle_claims
            audit_passed = False
            better = labels.get(oracle, "another option") if oracle else "no option yet"
            critical = [f"The synthesis recommends {labels[case.wrong_pick]}, which this brief's facts do not support; the better answer is {better}."]
        output = ProviderOutput(summary=f"{stage}: recommend {labels.get(pick, 'no option yet')}.", recommendation_option_id=pick,
                                reference_ids=refs, questions=[], assumptions=[], constraints=verdicts(case, brief, claims),
                                audit_passed=audit_passed, critical_defects=critical, dissent=[])
        return self._result(output, request)

    def _result(self, output, request):
        validate_output(output, request)
        return ProviderResult(output=output, cost_usd=CALL_COST, usage={"input_tokens": 100, "output_tokens": 100},
                              simulated=False, actual_provider=self.provider, actual_model=self.model)


# ------------------------------------------------------------------ one meeting


@dataclass
class Meeting:
    """One case run under one variant: its published report per phase and what happened on the way."""

    case: str
    variant: str
    seed: int
    reports: dict = field(default_factory=dict)
    status: str | None = None
    intake_questions: list = field(default_factory=list)
    attestations: list = field(default_factory=list)
    crash: str | None = None


def _run_facts(factory, run_id: str):
    with factory() as session:
        run = session.get(Run, run_id)
        return run.status, run.configuration.get("resolved_brief")


def _run_sim(case, directory: Path, seed: int) -> Meeting:
    meeting = Meeting(case.id, "sim", seed)
    engine, factory = driver.new_database(directory)
    try:
        configuration = run_configuration(legacy_settings(), "simulated")
        run_id = driver.seed(factory, brief=DraftBrief.model_validate(case.brief), configuration=configuration, suffix=f"{case.id.lower()}_{seed}")
        driver.drain(factory)
        confirmations = 0
        while confirmations < 2 and _run_facts(factory, run_id)[0] == "awaiting_input":
            with factory.begin() as session:
                run = session.get(Run, run_id)
                meeting.intake_questions.extend(run.configuration.get("questions", []))
                # The run fields POST /api/runs/{id}/clarifications sets for an unchanged brief (api/events.py clarify).
                # Like the gap round, this skips the rest of that route, including its checks, the brief revision, the
                # brief.confirmed event and the command record.
                run.configuration = {**run.configuration, "questions": [], "proposed_changes": [], "confirmed_by_command": "golden"}
                run.version += 1
                run.status, run.stage = "queued", "proposals"
                run.resumption_expires_at = utcnow() + timedelta(minutes=30)
                run.input_expires_at = None
                enqueue(session, run)
            confirmations += 1
            driver.drain(factory)
        meeting.status, _ = _run_facts(factory, run_id)
        meeting.reports["sim"] = driver.latest_report(factory, run_id)
    finally:
        engine.dispose()
    return meeting


def _run_live(case, variant: str, directory: Path, seed: int) -> Meeting:
    meeting = Meeting(case.id, variant, seed)
    engine, factory = driver.new_database(directory)
    try:
        configuration = run_configuration(legacy_settings(), "simulated")
        configuration.update(mode="live", funded=True)
        run_id = driver.seed(factory, brief=DraftBrief.model_validate(case.brief), configuration=configuration, suffix=f"{case.id.lower()}_{seed}")
        with factory.begin() as session:
            for policy in lock_policies(session, driver.OWNER):
                policy.spending_locked = False
                policy.limit_usd = OWNER_POLICY["limit_usd"]
                policy.metadata_json = {"daily_usd": OWNER_POLICY["daily_usd"], "monthly_usd": OWNER_POLICY["monthly_usd"]}
        registry = {name: ScriptedAdviser(name, case, variant) for name in PROVIDERS}
        driver.drain(factory, registry, ceiling=40)
        meeting.status, resolved = _run_facts(factory, run_id)
        meeting.reports["v1"] = driver.latest_report(factory, run_id)
        if meeting.reports["v1"] is not None and resolved is not None:
            meeting.attestations = attest_all(case, engine, directory, run_id, resolved, meeting.reports["v1"])
            meeting.reports["final"] = driver.latest_report(factory, run_id)
        else:
            meeting.reports["final"] = meeting.reports["v1"]
    finally:
        engine.dispose()
    return meeting


def attest_all(case, engine, directory: Path, run_id: str, resolved: dict, report: dict, owner: str = driver.OWNER) -> list:
    """A diligent, truthful owner records every attestation the real assessments route accepts."""
    from fastapi.testclient import TestClient

    from round_robin.api.auth import require_owner
    from round_robin.app import create_app

    app = create_app(str(engine.url), settings=replace(legacy_settings(), artifact_directory=directory / "private"))
    app.dependency_overrides[require_owner] = lambda: owner
    requirements = {item["id"]: item for item in resolved["hard_requirements"]}
    options = {item["id"]: item for item in resolved["options"]}
    rows = {row["option_id"]: row for row in report["comparison"]}
    log = []
    with TestClient(app, raise_server_exceptions=True) as client:
        view = client.get(f"/api/runs/{run_id}/assessments").json()
        version = view["run_version"]
        for target in view["targets"]:
            option_id = target["option_id"]
            scope, result, refs = planned_attestation(case, target, requirements, options, rows)
            if result is None:
                log.append((option_id, scope, refs))
                continue
            body = {"command_id": str(uuid4()), "expected_run_version": version, "target_type": target["target_type"],
                    "option_id": option_id, "requirement_id": target["requirement_id"], "target_hash": target["target_hash"],
                    "reference_ids": refs, "result": result, "attestation": ATTESTATION, "valid_until": None}
            response = client.post(f"/api/runs/{run_id}/assessments", json=body)
            if response.status_code == 201:
                version = response.json()["run_version"]
                log.append((option_id, scope, f"{result}: recorded"))
            else:
                log.append((option_id, scope, f"{result}: refused {response.status_code} {response.text[:120]}"))
    return log


def planned_attestation(case, target: dict, requirements: dict, options: dict, rows: dict):
    """What the diligent, truthful owner records for one assessment target, as (scope, result, reference IDs).

    Every complete quote is attested 'supported' with the passages the target offers; an incomplete one is not. A
    requirement is attested with the owner's truth (``owner_attests`` or the case's ``truth``) when it is pass, fail or
    not applicable, citing the option's own quote passage when offered and otherwise the first passage offered. When
    nothing is recorded, the result is None and the reason takes the place of the reference IDs.
    """
    option_id = target["option_id"]
    if target["target_type"] == "option_costs":
        row = rows.get(option_id)
        if row is None or row["total"] is None:
            return "costs", None, "not attested: quote incomplete"
        return "costs", "supported", target["reference_ids"]
    scope = requirement_key(requirements[target["requirement_id"]])
    owner_truth = case.owner_attests if case.owner_attests is not None else case.truth
    result = owner_truth.get((option_id, scope))
    if result not in {"pass", "fail", "not_applicable"}:
        return scope, None, "not attested: owner does not know"
    own = option_ref(options[option_id])
    refs = [own] if own in target["reference_ids"] else target["reference_ids"][:1]
    if not refs:
        return scope, None, "not attested: no current passage to cite"
    return scope, result, refs


def run_meeting(case, variant: str, *, seed: int = 0, workdir: Path | None = None) -> Meeting:
    """Run one case under one variant; a run that raises is recorded as a crash, never hidden."""
    scratch = Path(tempfile.mkdtemp(prefix=f"golden-{case.id.lower()}-{variant}-", dir=workdir))
    try:
        with live_configuration_bypass():
            if variant == "sim":
                return _run_sim(case, scratch, seed)
            return _run_live(case, variant, scratch, seed)
    except Exception as error:  # noqa: BLE001 - a crash is an outcome to report
        meeting = Meeting(case.id, variant, seed)
        meeting.crash = f"{type(error).__name__}: {error} | {traceback.format_exc()[-600:]}"
        return meeting
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ------------------------------------------------------------------ the suite


@dataclass
class SuiteResult:
    """Every meeting of a run of the suite, the judged report rows, and how long it took."""

    meetings: list
    rows: list
    seconds: float
    cpu_seconds: float


def judged_rows(case, meeting: Meeting) -> list[dict]:
    if meeting.crash is not None:
        return [crashed(case, meeting.variant, phase, meeting.crash) for phase in PHASES[meeting.variant]]
    return [judge(case, meeting.variant, phase, meeting.reports.get(phase)) for phase in PHASES[meeting.variant]]


def run_suite(cases, *, variants=None, seed: int = 0, workdir: Path | None = None) -> SuiteResult:
    """Run every case in each of its variants (``variants`` narrows them) and judge every published report."""
    started, cpu_started = time.monotonic(), time.process_time()
    meetings, rows = [], []
    for case in cases:
        for variant in variants_for(case):
            if variants is not None and variant not in variants:
                continue
            meeting = run_meeting(case, variant, seed=seed, workdir=workdir)
            meetings.append(meeting)
            rows.extend(judged_rows(case, meeting))
    return SuiteResult(meetings, rows, time.monotonic() - started, time.process_time() - cpu_started)



def decisions(meetings) -> list:
    """Every meeting's decision in each phase, as one arm per variant and phase (legacy-<variant>-<phase>)."""
    out = []
    for meeting in meetings:
        for phase in PHASES[meeting.variant]:
            report = None if meeting.crash is not None else meeting.reports.get(phase)
            out.append(decision_from_report(meeting.case, f"legacy-{meeting.variant}-{phase}", meeting.seed, report))
    return out
