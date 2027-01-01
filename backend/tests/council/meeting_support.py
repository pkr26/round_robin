"""Council meetings for the council tests and the register's council checks (rd-7-quick-executor). Not a test module: the
tests import it, and it imports no test module (IMPROVEMENT_PLAN 3.7, rule 4).

A meeting is started through the real preflight and Start routes of an in-process application (``start``), or seeded as
Start leaves a run when a test needs a configuration preflight would not give (``seed``), and is drained through the real
controller, worker, T3 advance and publication (``drain``), or advanced once (``advanced``). Its advisers are deliberation/simulator.py's scripted seats
behind the worker's adapter registry (``registry``), the legacy simulator answering legacy requests in the same database;
``Answers`` gives a seat the text a test writes, and ``Vendors`` puts each vendor's HTTP endpoint behind an
httpx.MockTransport for live meetings. ``over_budget_brief`` is a brief whose options each fail its must-have budget,
``sealed`` seals another report version of a run, and ``broken_ledger`` adds an operation that no ledger rule reads.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import json
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from round_robin.api.preflight import council_configuration, run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue, lock_policies, new_id
from round_robin.deliberation.agenda import build_pack
from round_robin.deliberation.simulator import Reading, Script, ScriptedSeat, Truth
from round_robin.domain.frame import frame_from_brief
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import PROVIDERS, ProviderResult
from round_robin.providers.http import HTTPProvider
from round_robin.providers.scripted_council import CouncilRequest, ScriptedCouncilProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports import integrity
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.tasks import execute_step

FAR_DEADLINE = "2099-12-15"
OWNER = "owner_council"


def brief(**changes) -> dict:
    """The suite's sample brief as JSON, with the far deadline FAR_DEADLINE and ``changes``."""
    return {**sample_brief().model_dump(mode="json"), "deadline": FAR_DEADLINE, **changes}


def over_budget_brief() -> dict:
    """The sample brief with a must-have budget of USD 100, which each option's priced lines already pass."""
    payload = copy.deepcopy(brief())
    for option in payload["options"]:
        if option["role"] == "status_quo":
            option["cost_components"][0]["amount"] = "900"
    for item in payload["hard_requirements"]:
        if item["id"] == "requirement_budget":
            item["threshold"], item["description"] = "100", "All-in cost must remain within USD 100 over the chosen horizon."
    return payload


def frame_and_pack(payload: dict | None = None, day: date | None = None):
    """The Frame and the evidence pack a council run builds from ``payload`` (orchestration/council_store.py)."""
    frame = frame_from_brief(DraftBrief.model_validate(payload or brief()))
    return frame, build_pack(frame, (), valuation_date=day or date.today())


def application(directory: Path, *, council: bool = True):
    settings = replace(Settings(), artifact_directory=directory / "artifacts", council=council)
    return create_app(f"sqlite:///{directory / 'council.db'}", settings=settings, initialize=True)


def command(**fields) -> dict:
    return {"command_id": str(uuid4()), **fields}


def create(client: TestClient, payload: dict | None = None) -> dict:
    response = client.post("/api/meetings", json=command(brief=payload or brief()))
    assert response.status_code == 201, response.text
    return response.json()


def preflight(client: TestClient, meeting: dict, *, council: bool = True, **fields):
    extra = {"protocol": "council-v1", "depth": "quick"} if council else {}
    return client.post(f"/api/meetings/{meeting['id']}/preflight", json=command(expected_draft_revision=meeting["draft_revision"], **extra, **fields))


def start(client: TestClient, payload: dict | None = None, *, council: bool = True) -> dict:
    """A meeting created, preflighted and started through the routes; its run's view."""
    meeting = create(client, payload)
    quote = preflight(client, meeting, council=council)
    assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
    response = client.post(f"/api/meetings/{meeting['id']}/runs", json=command(preflight_id=quote.json()["id"], expected_draft_revision=meeting["draft_revision"]))
    assert response.status_code == 202, response.text
    return response.json()


def seed(factory, configuration: dict, *, payload: dict | None = None, suffix: str = "one") -> str:
    """A queued run of ``payload`` under ``configuration``, saved as an accepted Start leaves it; its ID."""
    payload = payload or brief()
    with factory() as session, session.begin():
        if session.get(Owner, OWNER) is None:
            session.add(Owner(id=OWNER))
            session.flush()
        meeting_id, run_id, preflight_id = f"meeting_{suffix}", f"run_{suffix}", f"preflight_{suffix}"
        session.add(Meeting(id=meeting_id, owner_id=OWNER, title=payload["title"]))
        session.flush()
        session.add(PreflightRecord(id=preflight_id, meeting_id=meeting_id, owner_id=OWNER, draft_revision=payload["revision"], draft_hash="a" * 64,
                                    configuration_hash="b" * 64, payload={}, expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        run = Run(id=run_id, meeting_id=meeting_id, owner_id=OWNER, preflight_id=preflight_id, input_snapshot=payload,
                  configuration={**configuration, "input_manifest": [], "reuse_manifest": []}, initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(run)
        session.flush()
        enqueue(session, run)
    return run_id


def council_run_configuration(mode: str = "simulated") -> dict:
    return council_configuration(Settings(), mode, "quick")


def legacy_run_configuration(mode: str = "simulated") -> dict:
    return run_configuration(Settings(), mode)


class Advisers:
    """A registry entry: council requests go to the scripted seats, any other request to the legacy simulator."""

    def __init__(self, provider: str, seats: dict, faults: dict | None = None):
        self.council, self.legacy = ScriptedCouncilProvider(provider, seats=seats, faults=faults), SimulatedProvider(provider)
        self.provider, self.model, self.requests = provider, self.council.model, []

    def _adapter(self, request):
        return self.council if isinstance(request, CouncilRequest) else self.legacy

    def conservative_bound(self, request):
        return self._adapter(request).conservative_bound(request)

    def generate(self, request):
        self.requests.append(request)
        return self._adapter(request).generate(request)


def registry(scripts: dict, *, faults: dict | None = None, seed: int = 0) -> dict:
    """An adapter registry in which each provider answers each seat's opening with its script (a letter to a Script)."""
    seats = {letter: ScriptedSeat(letter, script, seed + index) for index, (letter, script) in enumerate(sorted(scripts.items()))}
    return {provider: Advisers(provider, seats, faults) for provider in PROVIDERS}


class Answers:
    """A registry entry whose council answers are the texts ``texts`` gives for each seat's letter (simulated, free)."""

    def __init__(self, provider: str, texts: dict):
        self.provider, self.model, self.texts, self.requests = provider, f"answers-{provider}", texts, []

    def conservative_bound(self, request):
        return Decimal("0")

    def generate(self, request):
        self.requests.append(request)
        return ProviderResult(None, Decimal("0"), {"input_tokens": 0, "output_tokens": 0}, True, self.provider, self.model, None, self.texts[request.role_slot])


def answers(texts: dict) -> dict:
    return {provider: Answers(provider, texts) for provider in PROVIDERS}


def advanced(factory, run_id: str) -> None:
    """One advance of the run through orchestration/controller.py advance_run, in a transaction of its own."""
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))


def drain(factory, registry: dict | None = None, ceiling: int = 40) -> None:
    """Advance each queued, running or cancel-requested run and execute each pending step until none is left, for at
    most ``ceiling`` rounds."""
    for _ in range(ceiling):
        with factory() as session:
            pending = list(session.scalars(select(Step.id).where(Step.status == "pending")))
            run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running", "cancel_requested"]))))
        for run_id in run_ids:
            with factory() as session, session.begin():
                from round_robin.orchestration.controller import isolate_transition
                isolate_transition(session, lock_work_run(session, run_id), advance_run, where="test drain")
        for step_id in pending:
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
        if not pending and not run_ids:
            return
    raise AssertionError("the meetings did not settle within the bounded drain")


#: Saved JSON nested 15,000 deep: PostgreSQL's JSON columns hold it (their parser refuses about 18,700 levels at the default
#: stack depth), and Python's JSON reader raises RecursionError on it (at about 10,000).
TOO_DEEP = '{"a":' * 15_000 + "1" + "}" * 15_000


def unreadable_json(factory) -> tuple[str, dict]:
    """A SQL value and its parameters that a JSON column holds and that does not decode when read: text cut short on
    SQLite, which stores JSON as text, and TOO_DEEP on PostgreSQL, whose JSON columns hold only valid JSON."""
    if factory.kw["bind"].dialect.name == "sqlite":
        return "'{'", {}
    return "CAST(:unreadable AS json)", {"unreadable": TOO_DEEP}


def broken_ledger(session, run) -> None:
    """An operation of the run that no ledger rule reads as an amount; the finish hold itself stays valid."""
    session.add(BudgetOperation(id=f"broken_{run.id}", run_id=run.id, owner_id=run.owner_id, kind="model", status="reserved", reserved_usd="nonsense",
                                metadata_json={"model_call": True, "step_id": None}))


def sealed(session, run_id: str, version: int, changes: dict | None = None, content: object = None) -> ReportVersion:
    """A sealed report version ``version`` of the run, whose content is ``content`` or version 1's with its own ID and
    version and ``changes``."""
    first = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id, ReportVersion.version == 1))
    report_id = new_id("report")
    content = {**first.content, "id": report_id, "version": version, **(changes or {})} if content is None else content
    row = ReportVersion(id=report_id, run_id=run_id, version=version, event_cutoff=first.event_cutoff, content=content, content_sha256=integrity.digest(content),
                        created_at=utcnow())
    session.add(row)
    session.flush()
    integrity.seal_report_version(session, row, event=None)
    return row


def attempts(factory, run_id: str) -> list:
    with factory() as session:
        return list(session.scalars(select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.authorized_at, Attempt.id)))


def steps(factory, run_id: str) -> dict:
    with factory() as session:
        return {step.role_slot_id: step for step in session.scalars(select(Step).where(Step.run_id == run_id))}


# --- scripts ------------------------------------------------------------------------------------------------------------

#: The sample brief's handles (frame_from_brief): O1 Option A, O2 Option B, O3 the status quo; K3 the replacement goal, a
#: must-have; E7 the owner's fact that both purchased systems meet the workflow need, E9 that keeping the current workflow
#: does not achieve the replacement goal.
READINGS = (Reading("O1", "K3", "pass", ("E7",)), Reading("O2", "K3", "pass", ("E7",)), Reading("O3", "K3", "fail", ("E9",), True))


def scripts(tops: str = "BBA") -> dict:
    """Oracle seats from A, one for each letter of ``tops`` (at most five), whose first choices are O1 for "A", O2 for "B"
    and DEFER for "D", each with READINGS."""
    rankings = {"A": ("O1", "O2", "O3"), "B": ("O2", "O1", "O3"), "D": ("DEFER", "O1", "O2", "O3")}
    return {letter: Script("oracle", Truth(rankings[top], READINGS)) for letter, top in zip("ABCDE", tops)}


# --- live vendors -------------------------------------------------------------------------------------------------------


def live_configuration() -> dict:
    """A funded live council run's configuration, with synthetic models, capabilities and prices (no key reaches a vendor)."""
    configuration = council_run_configuration()
    configuration.update(mode="live", funded=True, anthropic_api_version="2026-10-21")
    for provider in PROVIDERS:
        configuration["models"][provider] = "configured-alias"
        configuration["capabilities"][provider] = {"structured_text": True, "context_window_tokens": 400000}
        configuration["pricing"][provider] = {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                              "billable_output_bound_tokens": 16384, "reasoning_exposure_bounded": True}
    return configuration


def operator_configuration(models: dict | None = None) -> dict:
    """A funded operator provider configuration (schemas/provider_configuration.py), valid for an hour, with synthetic
    models, prices and capabilities, and ``models`` in place of its own."""
    now = utcnow()
    return {"version": "synthetic-config-v1", "funded": True, "prompt_version": "synthetic-prompts-v1",
            "models": {**{provider: f"synthetic-{provider}-model" for provider in PROVIDERS}, **(models or {})},
            "pricing": {provider: {"version": "synthetic-pricing-v1", "input_usd_per_million": "1", "output_usd_per_million": "2",
                                   "billable_output_bound_tokens": 16384, "reasoning_exposure_bounded": True, "effective_date": now.date().isoformat()}
                        for provider in PROVIDERS},
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000, "verified_at": now.isoformat(),
                                        "evidence_version": "synthetic-test-evidence-v1"} for provider in PROVIDERS},
            "limits": {"per_run_usd": "2", "owner_daily_usd": "10", "owner_monthly_usd": "50"}, "finish_policy": {"reserved_usd": "0.40"},
            "aggregate_funding": {"deployment_daily_usd": "10", "deployment_monthly_usd": "50", "owner_daily_usd": "8", "owner_monthly_usd": "40"},
            "anthropic_api_version": "2023-06-01", "expires_at": (now + timedelta(hours=1)).isoformat(),
            "fallbacks": {stage: list(PROVIDERS) for stage in ("intake", "synthesis", "audit")}, "research": {"enabled": False}}


def fund(factory, owner: str = OWNER, *, limit: str = "10") -> None:
    with factory.begin() as session:
        for policy in lock_policies(session, owner):
            policy.spending_locked, policy.limit_usd = False, limit
            policy.metadata_json = {"daily_usd": limit, "monthly_usd": "50"}


def envelope(provider: str, text: str) -> dict:
    """A completed answer carrying ``text`` in the vendor's documented shape."""
    if provider == "openai":
        return {"id": "resp_council", "object": "response", "status": "completed", "usage": {"input_tokens": 3000, "output_tokens": 400},
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}]}
    if provider == "anthropic":
        return {"id": "msg_council", "type": "message", "role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 3000, "output_tokens": 400}}
    return {"responseId": "g_council", "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 3000, "candidatesTokenCount": 400, "totalTokenCount": 3400}}


class Vendors:
    """Each vendor's endpoint behind an httpx.MockTransport: it answers a council request with the text ``answer`` gives for
    the seat whose packet it was sent, and keeps each body it was sent."""

    def __init__(self, answer):
        self.answer, self.bodies = answer, []

    def adapter(self, provider: str, configuration: dict) -> HTTPProvider:
        def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.bodies.append((provider, body))
            return httpx.Response(200, json=envelope(provider, self.answer(provider, body)))
        return HTTPProvider(provider, configuration, transport=httpx.MockTransport(handle), api_key="synthetic-key")

    def registry(self, configuration: dict) -> dict:
        return {provider: self.adapter(provider, configuration) for provider in PROVIDERS}
