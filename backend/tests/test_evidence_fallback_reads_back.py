"""Every report the evidence-integrity fallback publishes reads back for its owner (claims-discussion-6, docs/adr/0003).

When stored evidence or claims cannot be read at finalization, finalize_run publishes the limited report and the run
fails. The product's reader accepts a report that leaves out the saved obligation journal only as failed or cancelled
(reports/read_adapters.py, verify_report_journal), so a stored report row proves nothing by itself: each test here
opens the run the way its owner does, through read_runtime_report and GET /api/runs/{id}/report and /snapshot.

Offline: a private SQLite database, scripted in-process advisers, and the real worker, controller, reader and API. The
registered check (backend/tests/register/test_register_runtime.py) covers the finding's own arrangement; these tests
cover every ledger shape, both corruption encodings, the cancelled variant, the builder's status contract, and the
full report a later finalization publishes once the evidence reads again, including through the owner's retry after an
operator restores the passage.
"""
from datetime import timedelta
from decimal import Decimal
from typing import get_args
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from backend.tests.register.register_support import (PROVIDERS, ScriptedAdviser, allow_live_configuration, api_client, elapse_retry_wait,
                                                     fund, live_configuration, make_factory, seed)
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step, utcnow
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import PUBLICATION_BLOCKED, advance_run, validated_evidence
from round_robin.orchestration.reporting import build_invalid_brief_report, build_report
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.schemas.runtime import RuntimeDecisionReport
from round_robin.worker.tasks import execute_step

SENTINEL = "PRIVATE_SENTINEL_R5"
UNAVAILABLE = "Stored evidence could not be validated and is unavailable in this report."
FLAG = "comparison_unavailable_reason"
#: How a stored passage becomes unreadable: raw bytes that are not JSON (SQLite stores them as they are), or valid JSON of
#: the wrong shape, which PostgreSQL's JSON column stores as readily.
CORRUPTIONS = {"undecodable": '{"' + SENTINEL + '":', "wrong_shape": '{"' + SENTINEL + '": 1}'}
#: The structured objection in the discussion ledger: none, one naming neither an option nor a passage, one naming an
#: option, and one citing the first supplied passage.
SCOPES = ("none", "unscoped", "option_scoped", "cited")


@pytest.fixture
def live_factory(tmp_path):
    made = make_factory(tmp_path / "db")
    yield made
    made.kw["bind"].dispose()


def _cite(provider, request, n):
    return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None


def _objecting(scope, during_audit):
    """A script whose Gemini proposal raises one structured objection of ``scope``; ``during_audit`` runs once, while the
    first paid audit is in flight, and what it returns (an exception to raise, say) replaces that audit's answer."""
    state = {"audited": False}

    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google" and scope != "none":
            objection = DiscussionObjection(alias="new_objection_1", concern="Confirm the delivery terms before choosing.", severity="minor",
                                            option_id=request.brief["options"][1]["id"] if scope == "option_scoped" else None,
                                            reference_ids=[request.evidence[0]["id"]] if scope == "cited" else [])
            return {**_cite(provider, request, n), "objections": [objection.model_dump(mode="json")]}
        if request.stage == "audit" and not state["audited"]:
            state["audited"] = True
            override = during_audit(request)
            if override is not None:
                return override
        return _cite(provider, request, n)
    return script


def _start(factory, monkeypatch):
    """A funded live meeting, queued exactly as an accepted Start command leaves it."""
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, config=live_configuration())
    fund(factory)
    return run_id


def _drive(factory, run_id, script):
    """Advance the run and execute its steps, as the dispatcher and the worker do, until it stops."""
    registry = {provider: ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in PROVIDERS}
    for _ in range(40):
        with factory() as session:
            run = session.get(Run, run_id)
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
        if run.status not in {"queued", "running"}:
            return
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            elapse_retry_wait(factory, step_id)
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
    raise AssertionError("the meeting did not stop within 40 rounds")


def _corrupt_an_uncited_passage(factory, corruption):
    def corrupt(request):
        cited = request.evidence[0]["id"]
        target = next(item["id"] for item in reversed(request.evidence) if item["id"] != cited)
        with factory.begin() as session:
            session.execute(text("UPDATE evidence SET content=:raw WHERE id=:id"), {"raw": CORRUPTIONS[corruption], "id": target})
    return corrupt


def _opened(factory, tmp_path, run_id):
    """What the owner opens: the saved rows, the current report as the reader returns it, and the report and snapshot
    endpoints (the live workspace polls the snapshot)."""
    with factory() as session:
        rows = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version)))
        read_back = read_runtime_report(session, rows[-1]) if rows else None
    with api_client(factory, tmp_path) as client:
        return rows, read_back, client.get(f"/api/runs/{run_id}/report"), client.get(f"/api/runs/{run_id}/snapshot")


@pytest.mark.parametrize("corruption", sorted(CORRUPTIONS))
@pytest.mark.parametrize("scope", SCOPES)
def test_every_evidence_fallback_report_reads_back_for_its_owner(live_factory, monkeypatch, tmp_path, scope, corruption):
    """An uncited passage becomes unreadable while the paid audit is in flight. Whatever the ledger holds, the run fails
    with the limited report, and its owner can open it with the evidence withheld. The earlier revision of this fix
    published it as completed_with_limitations, which the reader rejects (503) whenever the journal holds an objection;
    an unscoped objection had read back at f1f0534, so that was a regression."""
    factory = live_factory
    run_id = _start(factory, monkeypatch)
    _drive(factory, run_id, _objecting(scope, _corrupt_an_uncited_passage(factory, corruption)))
    rows, read_back, report, snapshot = _opened(factory, tmp_path, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
    assert len(run.configuration.get("discussion_issues", [])) == (0 if scope == "none" else 1)
    assert (run.status, run.stop_reason) == ("failed", "evidence_integrity_failed")
    assert len(rows) == 1 and rows[0].content["execution_status"] == "failed" and UNAVAILABLE in rows[0].content["main_reasons"]
    assert read_back["id"] == rows[0].id and read_back["issues"] == [] and read_back["evidence_ids"] == []
    assert report.status_code == 200 and report.json()["id"] == rows[0].id
    assert snapshot.status_code == 200 and snapshot.json()["report"]["id"] == rows[0].id and snapshot.json()["evidence"] is None
    assert SENTINEL not in report.text + snapshot.text


def test_a_limited_report_is_published_only_for_a_failed_or_cancelled_run(live_factory, monkeypatch):
    """The reader accepts a redacted partial only as failed or cancelled, so the limited report's builder refuses every
    other status the report contract allows rather than publish a report its owner cannot open."""
    factory = live_factory
    run_id = _start(factory, monkeypatch)
    _drive(factory, run_id, _objecting("none", lambda request: None))
    usage = {"simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
             "unknown_operation_ids": [], "request_count": 0, "currency": "USD"}
    options = dict(stop_reason="evidence_integrity_failed", report_id="report_x", version=9, usage=usage, evidence=[],
                   invalid_brief=False, invalid_evidence=True)
    statuses = set(get_args(RuntimeDecisionReport.model_fields["execution_status"].annotation))
    assert {"completed", "completed_with_limitations", "failed", "cancelled"} <= statuses
    with factory() as session:
        run = session.get(Run, run_id)
        for status in sorted(statuses - {"failed", "cancelled"}):
            with pytest.raises(ValueError, match="only for a failed or cancelled run"):
                build_invalid_brief_report(run, [], status=status, **options)
        for status in ("failed", "cancelled"):
            assert build_invalid_brief_report(run, [], status=status, **options)["execution_status"] == status


@pytest.mark.parametrize("scope", SCOPES)
def test_a_later_report_after_the_evidence_reads_again_is_a_full_readable_one(live_factory, monkeypatch, tmp_path, scope):
    """An earlier finalization's fallback left its flag (say an operator repaired the row and the owner retried a
    stage). This finalization reads every passage and claim, so it drops the flag and publishes the full report:
    nothing says the evidence is unavailable, and the run is not quarantined. The earlier revision of this fix kept the
    flag, stripped the comparison and quarantined the run whenever the audit passed."""
    factory = live_factory
    run_id = _start(factory, monkeypatch)

    def stale_flag(request):
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            run.configuration = {**run.configuration, FLAG: "evidence_integrity_failed"}

    _drive(factory, run_id, _objecting(scope, stale_flag))
    rows, read_back, report, snapshot = _opened(factory, tmp_path, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        blocked = list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == "run.report_publication_blocked")))
    assert not blocked and (run.status, run.stop_reason) == ("completed", "protocol_complete")
    assert FLAG not in run.configuration
    content = rows[-1].content
    assert len(rows) == 1 and content["comparison"] and content["evidence_ids"] and UNAVAILABLE not in content["main_reasons"]
    assert len(content["issues"]) == (0 if scope == "none" else 1)
    assert read_back["id"] == rows[-1].id and report.status_code == 200 and report.json()["id"] == rows[-1].id
    assert snapshot.status_code == 200 and snapshot.json()["evidence"]


@pytest.mark.parametrize("scope", ["none", "cited"])
def test_a_retried_audit_after_the_passage_is_restored_publishes_the_full_report(live_factory, monkeypatch, tmp_path, scope):
    """The product's own path to a stale flag. The paid audit times out while an uncited passage becomes unreadable, so
    the run fails with the limited report and keeps its audit retryable. An operator restores the passage from a backup,
    and the owner retries the audit (POST /api/runs/{id}/retries). The retried run reads every passage again, so it drops
    the flag and publishes the full report. The earlier revision of this fix kept the flag, stripped the comparison, and
    quarantined the run once the retried audit passed."""
    from round_robin.providers.base import ProviderFailure

    factory = live_factory
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, config=live_configuration(expires_at=(utcnow() + timedelta(hours=1)).isoformat()))
    fund(factory)
    backup = {}

    def time_out_while_a_passage_breaks(request):
        cited = request.evidence[0]["id"]
        target = next(item["id"] for item in reversed(request.evidence) if item["id"] != cited)
        with factory.begin() as session:
            backup["id"] = target
            backup["raw"] = session.execute(text("SELECT content FROM evidence WHERE id=:id"), {"id": target}).scalar_one()
            session.execute(text("UPDATE evidence SET content=:raw WHERE id=:id"), {"raw": CORRUPTIONS["undecodable"], "id": target})
        return ProviderFailure("timeout", retryable=False, cost_usd=Decimal(0))

    script = _objecting(scope, time_out_while_a_passage_breaks)
    _drive(factory, run_id, script)
    with factory() as session:
        run = session.get(Run, run_id)
        audit = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "audit"))
        assert (run.status, run.stop_reason, run.configuration.get(FLAG)) == ("failed", "evidence_integrity_failed", "evidence_integrity_failed")
        assert (audit.status, audit.error_code) == ("failed", "timeout")
        version = run.version
    with factory.begin() as session:
        session.execute(text("UPDATE evidence SET content=:raw WHERE id=:id"), backup)
    with api_client(factory, tmp_path) as client:
        retried = client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": "audit"})
    assert retried.status_code == 200, retried.text
    _drive(factory, run_id, script)
    rows, read_back, report, snapshot = _opened(factory, tmp_path, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        blocked = list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == "run.report_publication_blocked")))
    assert not blocked and (run.status, run.stop_reason) == ("completed", "protocol_complete") and FLAG not in run.configuration
    assert [row.content["execution_status"] for row in rows] == ["failed", "completed"]
    content = rows[-1].content
    assert content["comparison"] and content["evidence_ids"] and UNAVAILABLE not in content["main_reasons"]
    assert len(content["issues"]) == (0 if scope == "none" else 1)
    assert read_back["id"] == rows[-1].id and report.status_code == 200 and report.json()["id"] == rows[-1].id
    assert snapshot.status_code == 200 and snapshot.json()["evidence"] and SENTINEL not in report.text + snapshot.text


def test_build_report_never_strips_the_comparison_for_a_stale_evidence_flag(live_factory, monkeypatch):
    """build_report runs only on evidence that was just read in full (finalize_run's full path, and the attestation
    route after reading every passage), so a flag left by an earlier fallback changes nothing in what it builds."""
    factory = live_factory
    run_id = _start(factory, monkeypatch)
    _drive(factory, run_id, _objecting("option_scoped", lambda request: None))
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.created_at, Step.id)))
        current = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        options = dict(status=run.status, stop_reason=run.stop_reason, report_id="report_rebuilt", version=2, usage=current["usage"],
                       evidence=validated_evidence(session, run), claims=[], published_at=utcnow())
        plain = build_report(run, steps, **options)
        run.configuration = {**run.configuration, FLAG: "evidence_integrity_failed"}
        flagged = build_report(run, steps, **options)
    assert current["comparison"] and current["issues"]
    assert flagged["comparison"] == plain["comparison"] and flagged["calculations"] == plain["calculations"]
    assert flagged["main_reasons"] == plain["main_reasons"] and UNAVAILABLE not in flagged["main_reasons"]
    assert [item["option_id"] for item in flagged["comparison"]] == [item["option_id"] for item in current["comparison"]]


def test_the_fallback_during_a_cancellation_publishes_a_readable_cancelled_report(live_factory, monkeypatch, tmp_path):
    """The owner presses Stop while the paid audit is in flight, and an uncited passage becomes unreadable meanwhile.
    The run stays cancelled, its limited report is cancelled, its owner can open it, and the paid audit is kept."""
    from round_robin.database.services import append_event, enqueue
    from round_robin.worker import tasks

    factory = live_factory
    run_id = _start(factory, monkeypatch)
    corrupt = _corrupt_an_uncited_passage(factory, "undecodable")

    def cancel_and_corrupt(request):
        corrupt(request)
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            # Exactly what POST /api/runs/{id}/cancel commits for a running run.
            run.status, run.stop_reason = "cancel_requested", "user_cancellation"
            run.version += 1
            run.execution_fence += 1
            append_event(session, run, "run.cancel_requested", {"message": "Cancellation committed; no new calls may be authorized"})
            enqueue(session, run, "finalize")

    _drive(factory, run_id, _objecting("cited", cancel_and_corrupt))
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    tasks.finalize_task(run_id)
    rows, read_back, report, snapshot = _opened(factory, tmp_path, run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        audit = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "audit"))
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == audit.id))
        ledger = session.get(BudgetOperation, attempt.id)
    assert (run.status, run.stop_reason) == ("cancelled", "user_cancellation")
    assert len(rows) == 1 and rows[0].content["execution_status"] == "cancelled" and read_back["id"] == rows[0].id
    assert report.status_code == 200 and snapshot.status_code == 200 and snapshot.json()["evidence"] is None
    assert (attempt.status, ledger.status, Decimal(ledger.settled_usd)) == ("succeeded", "settled", Decimal("0.07"))
    assert SENTINEL not in report.text + snapshot.text


def test_a_quarantined_run_stays_open_to_its_owner(live_factory, monkeypatch, tmp_path):
    """A run whose report raised is quarantined without a report. Its view and snapshot answer 200 and its report
    endpoint answers 404 report_pending, as ADR 0003 documents, and no view shows the error's private text."""
    from round_robin.orchestration import controller

    factory = live_factory
    run_id = _start(factory, monkeypatch)
    real = controller.build_report

    def failing(run, steps, **options):
        if run.id == run_id:
            raise ValueError(SENTINEL)
        return real(run, steps, **options)

    monkeypatch.setattr(controller, "build_report", failing)
    _drive(factory, run_id, _cite)
    with factory() as session:
        run = session.get(Run, run_id)
    assert (run.status, run.stop_reason, run.report_version) == ("failed", PUBLICATION_BLOCKED, 0)
    with api_client(factory, tmp_path) as client:
        view, snapshot, report = (client.get(f"/api/runs/{run_id}{path}") for path in ("", "/snapshot", "/report"))
    assert view.status_code == 200 and snapshot.status_code == 200 and snapshot.json()["report"] is None
    assert report.status_code == 404 and report.json()["error"]["code"] == "report_pending"
    assert SENTINEL not in view.text + snapshot.text + report.text
