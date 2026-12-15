"""The durability gate is a pause, and only a durability errno on an artifact write trips it (docs-eng-failure-ops-2).

One local storage fault must never fail the deployment's meetings or discard paid output. An artifact write that fails
with ENOSPC, EDQUOT, EIO or EROFS trips the gate (``operations/durability.py record_storage_failure``); every other
OSError, EMFILE and ENFILE among them, fails only its own export or request, and so does any render error. A failed
backup still trips the gate. While the gate holds, no new call is authorized: queued and running meetings wait, and a call
already in flight keeps its paid result. Once the operator has run ``storage-check --clear`` and then ``spend-lock
--unlock``, the meetings resume and complete with no second paid call for the same step. The spending lock that the gate
set pauses live meetings in the seconds between those two commands; the operator's own ``spend-lock`` stays the kill
switch it was (docs/adr/0006).

Offline: a private SQLite database per test, in-process advisers, and the real API, dispatcher, worker, controller and
operator CLI (``round_robin.ops``), whose settings and funding file are the test's own. The registered check
(backend/tests/register/test_register_runtime.py) drives the finding's own arrangement; these tests cover the plan's
acceptance (1) and (2) end to end, every errno (a property), every lock of the gate at every point of a meeting (a
property), the API's last-resort OSError handler and the operator's kill switch.
"""
import contextlib
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import errno
import io
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from backend.tests.register.register_support import (OWNER, PROVIDERS, ScriptedAdviser, allow_live_configuration, api_client, dispatcher_pass,
                                                     factory, fund, live_configuration, make_factory, meeting_brief, run_simulated, seed)  # noqa: F401 - factory is a fixture
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Outbox, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.operations.durability import DURABILITY_ERRNOS, durability_error, mark_failure, marker_pending, record_storage_failure, storage_check
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.reports.storage import ArtifactStore, StorageFailure
from round_robin.worker.tasks import execute_step

OTHER = "owner_other"
#: The funding file the operator's ``spend-lock --unlock`` applies in these tests.
FUNDING = {"versions": ["text_test"], "caps": {"deployment_daily_usd": "10", "deployment_monthly_usd": "50", "owner_daily_usd": "10", "owner_monthly_usd": "50"}}
#: A live meeting's calls when nothing goes wrong: intake, three proposals, synthesis and audit.
SOLO_CALLS = 6


def cite(provider, request, n):
    """A substantive live answer: a proposal or synthesis cites the first supplied passage."""
    return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None


def share_directories(factory, tmp_path) -> tuple[Path, Path]:
    """Give the dispatcher and workers the same artifact and control directories as ``api_client`` gives the API."""
    artifacts, control = Path(tmp_path) / "private", Path(tmp_path) / "durability-control"
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    return artifacts, control


def operator(monkeypatch, factory, *argv) -> tuple[int, dict]:
    """Run one operator command, ``python -m round_robin.ops <argv>``, against this test's deployment."""
    from round_robin import ops
    info = factory.kw["info"]
    url = factory.kw["bind"].url.render_as_string(hide_password=False)
    settings = replace(Settings(), database_url=url, artifact_directory=Path(info["artifact_directory"]),
                       durability_control_directory=Path(info["durability_control_directory"]) if info.get("durability_control_directory") else None)
    with monkeypatch.context() as patch:
        patch.setattr(ops, "Settings", lambda: settings)
        patch.setattr(ops, "configure_database", lambda actual: (lambda engine: (engine, sessionmaker(engine, expire_on_commit=False, info=dict(info))))(create_engine(actual)))
        patch.setattr(ops, "funding_configuration", lambda actual: FUNDING)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = ops.main(list(argv))
    return status, json.loads(output.getvalue())


def flags(factory) -> dict:
    with factory.begin() as session:
        deployment, _ = lock_policies(session, "owner_operator")
        data = deployment.metadata_json
        return {"durability_compromised": bool(data.get("durability_compromised")), "dispatch_locked": bool(data.get("dispatch_locked")),
                "spending_locked": deployment.spending_locked, "durability_spending_locked": bool(data.get("durability_spending_locked"))}


def state(factory, run_id: str) -> tuple:
    with factory() as session:
        run = session.get(Run, run_id)
        return run.status, run.stop_reason


def attempts(factory, run_id: str) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id))


def kept(factory, step_id: str) -> bool:
    """Whether a step's paid result was kept: the step succeeded with the attempt's response and settled usage."""
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        return (step.status, step.lease_owner) == ("succeeded", None) and attempt.response_json == step.result_json and ledger.status == "settled"


def elapse_republication(factory) -> None:
    """Let the dispatcher's 15-second republication delay pass for work that was delivered but not executed."""
    with factory.begin() as session:
        for item in session.scalars(select(Outbox).where(Outbox.status == "published")):
            item.published_at = utcnow() - timedelta(seconds=16)


def drive(factory, registry, rounds: int = 4) -> None:
    """Dispatcher passes, with the republication delay elapsing between them, as the real loop runs for a minute or two."""
    for _ in range(rounds):
        elapse_republication(factory)
        dispatcher_pass(factory, registry, passes=8)


def sent(registry, *, run_id=None, step_id=None) -> int:
    return sum((run_id is None or request.run_id == run_id) and (step_id is None or request.step_id == step_id)
               for adviser in registry.values() for request in adviser.requests)


class Meetings:
    """Two funded live meetings of different owners in one deployment: A runs, B waits behind it for the admission slot.

    ``during`` runs once, while A's first proposal is in flight (after its call was authorized and sent)."""

    def __init__(self, factory, monkeypatch, during):
        allow_live_configuration(monkeypatch)
        self.a = seed(factory, suffix="a", config=live_configuration())
        self.b = seed(factory, suffix="b", owner=OTHER, config=live_configuration())
        for owner in (OWNER, OTHER):
            fund(factory, owner)
        self.fenced = {}

        def script(provider, request, n):
            if request.run_id == self.a and request.stage == "proposal" and not self.fenced:
                self.fenced["step"] = request.step_id
                during()
            return cite(provider, request, n)

        self.registry = {provider: ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in PROVIDERS}


def export_failing(client, run_id: str, *, where: str, code: int) -> dict:
    """One export of a saved report whose render or artifact write fails with OSError(code)."""
    from round_robin.api import artifacts as route
    report = client.get(f"/api/runs/{run_id}/report").json()
    failure = OSError(code, os.strerror(code))
    with pytest.MonkeyPatch.context() as patch:
        if where == "render":
            patch.setattr(route, "render_saved_report", lambda *args, **kwargs: (_ for _ in ()).throw(failure))
        else:
            patch.setattr(ArtifactStore, "put", lambda self, content, **kwargs: (_ for _ in ()).throw(failure))
        response = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "markdown"})
    assert response.status_code == 200, response.text
    return response.json()


ERRNOS = sorted(errno.errorcode)
#: The only errnos that may trip the gate (IMPROVEMENT_PLAN 7.4 fix #6), written out here so no test derives it from the product.
DURABLE = frozenset({errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS})


def test_only_a_durability_errno_on_an_artifact_write_trips_the_gate(tmp_path):
    """A property over every errno this platform defines, an OSError without one, and errors that are not OSErrors: only
    ENOSPC, EDQUOT, EIO and EROFS record the gate (the marker and the database flags); everything else changes nothing."""
    assert DURABILITY_ERRNOS == DURABLE
    quiet = make_factory(tmp_path / "quiet")
    artifacts, control = tmp_path / "quiet" / "artifacts", tmp_path / "quiet" / "control"
    harmless = [OSError(code, os.strerror(code)) for code in ERRNOS if code not in DURABLE]
    harmless += [OSError("an OSError without an errno"), FileNotFoundError(errno.ENOENT, "gone"), ValueError("not an OSError"), StorageFailure("integrity")]
    for error in harmless:
        assert not durability_error(error) and not record_storage_failure(quiet, error, artifact_directory=artifacts, control_directory=control), error
    assert not marker_pending(artifacts, control_directory=control) and flags(quiet) == {
        "durability_compromised": False, "dispatch_locked": False, "spending_locked": True, "durability_spending_locked": False}
    quiet.kw["bind"].dispose()
    for code in sorted(DURABLE):
        tripped = make_factory(tmp_path / f"errno_{code}")
        artifacts, control = tmp_path / f"errno_{code}" / "artifacts", tmp_path / f"errno_{code}" / "control"
        error = OSError(code, os.strerror(code))
        assert durability_error(error) and record_storage_failure(tripped, error, artifact_directory=artifacts, control_directory=control)
        assert marker_pending(artifacts, control_directory=control) and flags(tripped) == {
            "durability_compromised": True, "dispatch_locked": True, "spending_locked": True, "durability_spending_locked": True}
        tripped.kw["bind"].dispose()


@pytest.mark.parametrize("where, code", [("write", errno.EMFILE), ("write", errno.ENFILE), ("write", errno.EACCES), ("write", errno.EPERM),
                                         ("render", errno.EMFILE), ("render", errno.ENOSPC)],
                         ids=lambda value: errno.errorcode[value] if isinstance(value, int) else value)
def test_an_export_that_fails_without_a_durability_errno_fails_only_itself(factory, monkeypatch, tmp_path, where, code):
    """Acceptance (1): while meeting A's paid proposal is in flight and B waits, one export fails with EMFILE (or ENFILE, a
    permission error, or any error while rendering). Only that export fails (export_storage_failed): /ready stays ready,
    another owner's write succeeds, the deployment is not locked, and both meetings go on and complete as they would have."""
    share_directories(factory, tmp_path)
    done = run_simulated(factory, suffix="done").run_id
    observed = {}
    with api_client(factory, tmp_path) as client, api_client(factory, tmp_path, owner=OTHER) as other:
        def during():
            observed["export"] = export_failing(client, done, where=where, code=code)
            observed["ready"] = client.get("/ready").status_code
            observed["write"] = other.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).status_code
            observed["flags"] = flags(factory)

        meetings = Meetings(factory, monkeypatch, during)
        drive(factory, meetings.registry)
    assert meetings.fenced, "the export must fail while one of meeting A's paid proposals is in flight"
    assert (observed["export"]["status"], observed["export"]["error"], observed["export"]["download_url"]) == ("failed", "export_storage_failed", None)
    assert observed["ready"] == 200 and observed["write"] == 201
    assert observed["flags"] == {"durability_compromised": False, "dispatch_locked": False, "spending_locked": False, "durability_spending_locked": False}
    assert not marker_pending(tmp_path / "private", control_directory=tmp_path / "durability-control")
    assert state(factory, meetings.a) == state(factory, meetings.b) == ("completed", "protocol_complete")
    assert sent(meetings.registry, run_id=meetings.a) == sent(meetings.registry, run_id=meetings.b) == SOLO_CALLS
    assert sent(meetings.registry, step_id=meetings.fenced["step"]) == 1


@pytest.mark.parametrize("trigger", ["export_enospc", "failed_backup", "export_enospc_and_failed_backup"])
def test_the_gate_pauses_both_meetings_until_the_operator_recovers_and_then_they_complete(factory, monkeypatch, tmp_path, trigger):
    """Acceptance (2), with the verifier's combined failure: while meeting A's paid proposal is in flight and B waits, an
    export hits ENOSPC on its artifact write, a backup fails, or both. The gate engages with its marker, both meetings
    pause rather than fail, and the in-flight result is kept. The operator then makes a verified backup if one failed,
    runs storage-check --clear, and only a few dispatcher passes later spend-lock --unlock: the meetings stay paused in
    between, then resume and complete, with no second paid call for the step that was in flight."""
    artifacts, control = share_directories(factory, tmp_path)
    done = run_simulated(factory, suffix="done").run_id
    locked = tmp_path / "unwritable-backups"
    locked.mkdir()
    observed = {}
    try:
        with api_client(factory, tmp_path) as client:
            def during():
                if "export" in trigger:
                    observed["export"] = export_failing(client, done, where="write", code=errno.ENOSPC)
                if "backup" in trigger:
                    os.chmod(locked, 0o500)
                    observed["backup"] = operator(monkeypatch, factory, "backup", str(locked / "nightly"))
                observed["ready"] = client.get("/ready").status_code

            meetings = Meetings(factory, monkeypatch, during)
            dispatcher_pass(factory, meetings.registry, passes=3)
            assert meetings.fenced, "the gate must engage while one of meeting A's paid proposals is in flight"
            paused = attempts(factory, meetings.a)
            drive(factory, meetings.registry, rounds=2)
            during_gate = {"a": state(factory, meetings.a), "b": state(factory, meetings.b), "attempts": attempts(factory, meetings.a),
                           "kept": kept(factory, meetings.fenced["step"]), "marker": marker_pending(artifacts, control_directory=control)}
            os.chmod(locked, 0o700)
            if "backup" in trigger:
                assert operator(monkeypatch, factory, "storage-check", "--clear")[0] == 1, "a failed backup needs a new verified backup first"
                assert operator(monkeypatch, factory, "backup", str(tmp_path / "verified-backup"))[0] == 0
            assert operator(monkeypatch, factory, "storage-check", "--clear") == (0, {
                "status": "storage_checked", "retained_artifacts_verified": 0, "durability_gate_cleared": True, "spending_unlocked": False, "provider_requests": 0})
            drive(factory, meetings.registry, rounds=2)
            between = {"a": state(factory, meetings.a), "b": state(factory, meetings.b), "attempts": attempts(factory, meetings.a),
                       "ready": client.get("/ready").status_code, "flags": flags(factory)}
            assert operator(monkeypatch, factory, "spend-lock", "--unlock", "--owner", OWNER)[0] == 0
            drive(factory, meetings.registry)
    finally:
        os.chmod(locked, 0o700)
    if "export" in trigger:
        assert (observed["export"]["status"], observed["export"]["error"]) == ("failed", "export_storage_failed")
    if "backup" in trigger:
        assert observed["backup"] == (1, {"status": "blocked", "reason": "operation_failed; inspect protected local diagnostics"})
    assert observed["ready"] == 503
    assert during_gate == {"a": ("running", None), "b": ("queued", None), "attempts": paused, "kept": True, "marker": True}
    assert between == {"a": ("running", None), "b": ("queued", None), "attempts": paused, "ready": 200,
                       "flags": {"durability_compromised": False, "dispatch_locked": False, "spending_locked": True, "durability_spending_locked": True}}
    assert flags(factory) == {"durability_compromised": False, "dispatch_locked": False, "spending_locked": False, "durability_spending_locked": False}
    assert state(factory, meetings.a) == state(factory, meetings.b) == ("completed", "protocol_complete")
    assert sent(meetings.registry, step_id=meetings.fenced["step"]) == 1
    assert sent(meetings.registry, run_id=meetings.a) == sent(meetings.registry, run_id=meetings.b) == SOLO_CALLS


class DatabaseDown:
    """A session factory whose database cannot record anything, so mark_failure saves only the independent marker."""

    def begin(self):
        raise SQLAlchemyError("synthetic database outage")


#: Each lock of the gate, engaged on its own: the marker with the database flags (the documented primary path), the database
#: flags alone (the marker could not be written), the marker alone (the database could not record it), and the gate's own
#: spending lock alone (after storage-check --clear, before spend-lock --unlock).
GATES = ("marker", "database_only", "marker_only", "spending_lock")
#: Where the meeting is when the gate engages: queued for admission, running with its next step published but not sent,
#: or with a paid call in flight.
POSITIONS = ("queued", "before_send", "in_flight")


def engage(gate, factory, artifacts, control, tmp_path) -> None:
    if gate in {"marker", "spending_lock"}:
        assert record_storage_failure(factory, OSError(errno.ENOSPC, "No space left on device"), artifact_directory=artifacts, control_directory=control)
        if gate == "spending_lock":
            storage_check(factory, artifacts, clear=True, control_directory=control)
    elif gate == "database_only":
        blocked = tmp_path / "not-a-directory"
        blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
        assert mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
    else:
        assert mark_failure(DatabaseDown(), "artifact_storage_failed", artifact_directory=artifacts, control_directory=control)


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("gate", GATES)
def test_no_lock_of_the_gate_fails_a_meeting_wherever_it_lands(factory, monkeypatch, tmp_path, gate, position):
    """A property over each lock of the gate and each point of a live meeting: the meeting is never finalized by the gate,
    nothing is authorized while it holds, the worker's pre-send path claims nothing, a call in flight keeps its result,
    and after storage-check --clear and spend-lock --unlock the meeting completes with every step sent once."""
    artifacts, control = share_directories(factory, tmp_path)
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix="gate", config=live_configuration())
    fund(factory, OWNER)
    fenced = {}

    def script(provider, request, n):
        if position == "in_flight" and request.stage == "intake" and not fenced:
            fenced["step"] = request.step_id
            engage(gate, factory, artifacts, control, tmp_path)
        return cite(provider, request, n)

    registry = {provider: ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in PROVIDERS}
    if position == "before_send":
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        with factory() as session:
            step = session.scalar(select(Step).where(Step.run_id == run_id, Step.status == "pending"))
        engage(gate, factory, artifacts, control, tmp_path)
        delivered = execute_step(step.id, session_factory=factory, adapter_registry=registry)
        with factory() as session:
            after = session.get(Step, step.id)
            assert delivered == {"status": "dispatch_paused", "code": "durability_compromised" if gate in {"marker", "marker_only"} else "dispatch_paused"}
            assert (after.status, after.lease_owner, after.infrastructure_claims, after.calls) == ("pending", None, step.infrastructure_claims, 0)
    elif position == "queued":
        engage(gate, factory, artifacts, control, tmp_path)
    drive(factory, registry, rounds=2)
    assert state(factory, run_id) == (("queued" if position == "queued" else "running"), None)
    assert attempts(factory, run_id) == (1 if position == "in_flight" else 0), "a call was authorized while the gate held"
    if position == "in_flight":
        assert kept(factory, fenced["step"]), "the gate discarded the paid result of the call in flight"
    assert operator(monkeypatch, factory, "storage-check", "--clear")[0] == 0
    drive(factory, registry, rounds=1)
    assert state(factory, run_id)[0] not in TERMINAL and attempts(factory, run_id) == (1 if position == "in_flight" else 0)
    assert operator(monkeypatch, factory, "spend-lock", "--unlock", "--owner", OWNER)[0] == 0
    drive(factory, registry)
    with factory() as session:
        steps = list(session.scalars(select(Step.id).where(Step.run_id == run_id)))
    assert state(factory, run_id) == ("completed", "protocol_complete")
    assert sent(registry, run_id=run_id) == SOLO_CALLS and all(sent(registry, step_id=step_id) == 1 for step_id in steps)


def test_the_operators_own_spend_lock_still_refuses_a_live_meetings_next_call(factory, monkeypatch, tmp_path):
    """The gate's spending lock pauses; the operator's own ``spend-lock`` is the kill switch, as before: after the gate is
    cleared, an explicit lock drops the gate's mark, and the live meeting's next paid authorization is refused with
    spending_locked, which ends it without sending anything."""
    artifacts, control = share_directories(factory, tmp_path)
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix="kill", config=live_configuration())
    fund(factory, OWNER)
    registry = {provider: ScriptedAdviser(provider, cite, cost=Decimal("0.07")) for provider in PROVIDERS}
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    assert record_storage_failure(factory, OSError(errno.EIO, "Input/output error"), artifact_directory=artifacts, control_directory=control)
    assert operator(monkeypatch, factory, "storage-check", "--clear")[0] == 0
    assert operator(monkeypatch, factory, "spend-lock") == (0, {"spending_locked": True, "provider_requests": 0})
    assert flags(factory)["durability_spending_locked"] is False
    drive(factory, registry, rounds=1)
    assert state(factory, run_id)[1] == "spending_locked" and sent(registry) == 0


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM, errno.EMFILE, errno.ENFILE],
                         ids=lambda code: errno.errorcode[code])
def test_an_os_error_that_escapes_a_route_trips_the_gate_only_for_a_durability_errno(factory, tmp_path, code):
    """The API's last-resort OSError handler answers 503 storage_unavailable for every OSError, but records the gate only
    for a durability errno: a permission error or descriptor exhaustion leaves the deployment ready and writable."""
    share_directories(factory, tmp_path)
    client = api_client(factory, tmp_path)

    @client.app.post("/api/test-storage-fault")
    def failing_write():
        raise OSError(code, os.strerror(code))

    with client:
        response = client.post("/api/test-storage-fault")
        ready = client.get("/ready").status_code
        written = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).status_code
    assert response.status_code == 503 and response.json()["error"]["code"] == "storage_unavailable"
    durable = code in DURABLE
    assert (ready, written) == ((503, 503) if durable else (200, 201))
    assert flags(factory)["durability_compromised"] is durable and marker_pending(tmp_path / "private", control_directory=tmp_path / "durability-control") is durable


def test_a_queued_meeting_whose_ticket_passes_during_the_gate_ends_unsent_when_meetings_resume(factory, monkeypatch, tmp_path):
    """The gate does not stretch a queued meeting's 30-minute admission ticket, which bounds how late its owner's Start
    may still spend money. A ticket that passes while the gate holds ends that meeting with admission_expired once the
    meetings resume, with nothing sent or charged; it is never failed by the gate itself."""
    artifacts, control = share_directories(factory, tmp_path)
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix="late", config=live_configuration())
    fund(factory, OWNER)
    registry = {provider: ScriptedAdviser(provider, cite, cost=Decimal("0.07")) for provider in PROVIDERS}
    assert record_storage_failure(factory, OSError(errno.ENOSPC, "No space left on device"), artifact_directory=artifacts, control_directory=control)
    drive(factory, registry, rounds=1)
    with factory.begin() as session:
        session.get(Run, run_id).initial_admission_expires_at = utcnow() - timedelta(seconds=1)
    drive(factory, registry, rounds=1)
    assert state(factory, run_id) == ("queued", None)
    assert operator(monkeypatch, factory, "storage-check", "--clear")[0] == 0
    drive(factory, registry, rounds=1)
    assert state(factory, run_id) == ("queued", None)
    assert operator(monkeypatch, factory, "spend-lock", "--unlock", "--owner", OWNER)[0] == 0
    drive(factory, registry, rounds=1)
    assert state(factory, run_id) == ("failed", "admission_expired") and sent(registry) == 0 and attempts(factory, run_id) == 0
