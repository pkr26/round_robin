"""Explicit owner attestation of exact saved inputs; never source-wide verification."""
from copy import deepcopy
import logging
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from round_robin.database.claim_models import ReuseRecord
from round_robin.database.models import EvidenceRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import append_event, new_id
from round_robin.orchestration.council_attestations import AttestationRefused, attest, page
from round_robin.orchestration.council_store import UNDECODABLE
from round_robin.orchestration.policies import fenced
from round_robin.orchestration.reporting import build_report
from round_robin.reports import integrity
from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report, read_stored_evidence
from round_robin.research.claims import ClaimRejected
from round_robin.research.discussion import assessment_expiry, assessment_target, current_assessments, expired_quote_refs
from round_robin.research.reuse import claim_packet
from round_robin.schemas.briefs import quote_facts
from round_robin.schemas.discussion import MAX_ASSESSMENTS, AssessmentPage, ScopedAssessment, ScopedAssessmentCommand
from .auth import get_db, require_owner
from .commands import command_begin, command_commit, fail
from .council_views import UNREADABLE
from .events import council_run, latest_report, ledger_unavailable, owned_run

logger = logging.getLogger(__name__)
router = APIRouter()

SCOPE_NOTICE = ("Owner attestations bind exact inputs and cited passages; they do not establish independent supplier verification or "
                "model accuracy. An attestation for an option may cite only that option's own passages and passages tied to no option.")


def _readable_run(session, run_id, owner, *, lock=False):
    """The owner's run (events.py owned_run); UnreadableReport, which answers 503 saved_result_unavailable, when its row does not
    decode or its configuration is not a mapping."""
    try:
        run = owned_run(session, run_id, owner, lock=lock)
    except UNDECODABLE:
        raise UnreadableReport("The run's saved row could not be decoded") from None
    if not isinstance(run.configuration, dict):
        raise UnreadableReport("The run's saved configuration is not a mapping")
    return run


def _evidence(session, run):
    try:
        rows = list(session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run.id)))
    except UNDECODABLE:
        raise UnreadableReport("A saved passage of the run could not be decoded") from None
    return {row.id: read_stored_evidence(row, run_id=run.id, owner_id=run.owner_id, meeting_id=run.meeting_id) for row in rows}


def _cost_sources(option):
    """The sources of the option's cost lines and of its tax and exchange rate lines (schemas/briefs.py quote_facts)."""
    return {entry["source_ref"] for _, entry in quote_facts(option)}


def _quote_options(run):
    """The run's quote passages, each with the IDs of the options whose quote facts cite it.

    Evidence preparation makes one passage for each quote source, lists it in source_aliases and points every quote fact
    of the resolved brief at it (orchestration/controller.py plan_input_evidence and prepare_evidence). A quote passage
    that no quote fact cites is listed with no option, so it is not taken for a source tied to no option. A run that never
    prepared its evidence has neither, and no quote passage: its submitted brief's quote facts cite the owner's aliases.
    """
    brief = run.configuration.get("resolved_brief", {})
    options = {reference: set() for reference in run.configuration.get("source_aliases", {}).values()}
    for option in brief.get("options", []):
        for _, entry in quote_facts(option):
            options.setdefault(entry["source_ref"], set()).add(option["id"])
    return options


def passage_options(session, run, references):
    """Map each of the run's passages to the frozenset of option IDs it belongs to, or to None when it is tied to no option.

    A quote passage belongs to the options whose quote facts cite it (_quote_options). A passage imported from the parent
    run (research/reuse.py import_parent_items) belongs to whatever its original belonged to in the run that made it,
    followed back through each earlier import, so a copy of a rival's quote stays the rival's. The passages of an upload or
    of a retrieved page, and copies of them, are tied to no option. An imported passage whose original cannot be traced
    (its run has no parent in the same meeting, its import record names another run, or the chain comes back to a run
    already read) gets the empty set: it belongs to no option of this run and is in no option's scope (tests-slice-1-6).
    """
    result = {}
    # Each passage still to place, by its ID in the run being read (this run, then its parent, ...) -> its ID in this run.
    pending = {reference: reference for reference in references}
    current, seen = run, {run.id}
    while pending:
        quotes = _quote_options(current)
        result.update({own: frozenset(quotes[reference]) for reference, own in pending.items() if reference in quotes})
        imported = {reference: own for reference, own in pending.items() if reference not in quotes}
        records = {}
        if imported:
            records = {child: (parent_run_id, parent_id) for child, parent_run_id, parent_id in session.execute(
                select(ReuseRecord.child_id, ReuseRecord.parent_run_id, ReuseRecord.parent_id).where(
                    ReuseRecord.run_id == current.id, ReuseRecord.kind == "evidence", ReuseRecord.child_id.in_(sorted(imported))))}
        parent = session.get(Run, current.parent_run_id) if records and current.parent_run_id else None
        traceable = parent is not None and parent.id not in seen and (parent.owner_id, parent.meeting_id) == (run.owner_id, run.meeting_id)
        pending = {}
        for reference, own in imported.items():
            if reference not in records:
                result[own] = None
            elif traceable and records[reference][0] == parent.id:
                pending[records[reference][1]] = own
            else:
                result[own] = frozenset()
        if pending:
            current = parent
            seen.add(parent.id)
    return result


def attestation_scope(options_by_passage, option_id):
    """The passages an attestation for option_id may cite: the option's own, and those tied to no option. A passage of
    other options only, or one placed with no option of this run, is out of its scope (IMPROVEMENT_PLAN 2.7, party-bound
    evidence; docs/adr/0022)."""
    return {reference for reference, options in options_by_passage.items() if options is None or option_id in options}


def _requirement_sources(options_by_passage, option_id, brief, today):
    """The passages offered for, and accepted by, a requirement of option_id: those in its scope that no expired applicable
    quote line cites."""
    return attestation_scope(options_by_passage, option_id) - expired_quote_refs(brief, today)


def assessment_view(session, run, *, now=None):
    evidence = _evidence(session, run)
    brief = run.configuration.get("resolved_brief", run.input_snapshot)
    now = now or utcnow()
    today = now.astimezone(ZoneInfo(brief.get("timezone", "America/Phoenix"))).date()
    options_by_passage = passage_options(session, run, evidence)
    targets = []
    for option in brief.get("options", []):
        refs = sorted(_cost_sources(option) & evidence.keys())
        targets.append({"target_type": "option_costs", "option_id": option["id"], "requirement_id": None,
            "target_hash": assessment_target(run, "option_costs", option["id"]), "label": f"Complete cost inputs: {option['label']}", "reference_ids": refs})
        requirement_refs = sorted(_requirement_sources(options_by_passage, option["id"], brief, today))
        for requirement in brief.get("hard_requirements", []):
            if requirement["metric"] != "total_cost":
                targets.append({"target_type": "requirement", "option_id": option["id"], "requirement_id": requirement["id"],
                    "target_hash": assessment_target(run, "requirement", option["id"], requirement["id"]),
                    "label": f"{option['label']}: {requirement['description']}", "reference_ids": requirement_refs})
    return {"items": deepcopy(run.configuration.get("evidence_assessments", [])), "current_items": current_assessments(run, evidence, now=now),
        "targets": targets, "run_version": run.version, "scope_notice": SCOPE_NOTICE}


# A council meeting's attestations are orchestration/council_attestations.py's (docs/adr/0031).
def _council_page(session, run, now):
    try:
        return page(session, run, now=now)
    except UNREADABLE:
        raise UnreadableReport("The run's stored attestations could not be read") from None


# Every refusal is a 4xx that says nothing was committed, so the workspace can clear its pending command.
def _attest_council(session, run, body, now):
    try:
        if fenced(run) or ledger_unavailable(session, run):
            raise AttestationRefused("council_run_fenced")
        attest(session, run, body, now=now)
        return {**page(session, run, now=now), "report_version": run.report_version}
    except AttestationRefused as refused:
        fail(refused.code, refused.message, 422 if refused.code == "attestation_reference_out_of_scope" else 409)
    except UNREADABLE as error:
        logger.warning("Run %s: an attestation is refused, because the meeting's stored state does not verify (%s)", run.id, type(error).__name__)
        fail("council_state_unverified", "This meeting's stored state could not be verified, so its decision is not computed again")


@router.get("/api/runs/{run_id}/assessments", response_model=AssessmentPage)
def read_assessments(run_id: str, owner=Depends(require_owner), session: Session = Depends(get_db)):
    run = _readable_run(session, run_id, owner)
    return _council_page(session, run, utcnow()) if council_run(run) else assessment_view(session, run)


@router.post("/api/runs/{run_id}/assessments", status_code=201, response_model=AssessmentPage)
def attest_inputs(run_id: str, body: ScopedAssessmentCommand, request: Request, owner=Depends(require_owner), session: Session = Depends(get_db)):
    with session.begin():
        prior = command_begin(session, request, owner, body.command_id, "attest_inputs", {"run_id": run_id, **body.model_dump(mode="json")})
        if prior:
            return prior.result
        run = _readable_run(session, run_id, owner, lock=True)
        if run.version != body.expected_run_version:
            fail("run_version_conflict", "Reopen the current run before recording an attestation")
        if run.status not in {"completed", "completed_with_limitations", "failed", "cancelled"}:
            fail("assessment_run_active", "Wait until discussion stops before attesting its exact saved inputs")
        if council_run(run):
            result = _attest_council(session, run, body, utcnow())
            command_commit(session, request, owner, body.command_id, "attest_inputs", result, resource_id=run.id, meeting_id=run.meeting_id, status_code=201)
            return result
        if run.configuration.get("saved_state_unavailable") is True:
            fail("saved_state_integrity_failed", "Saved state could not be verified; no new assessment report can be created.", 503, "read")
        if ledger_unavailable(session, run):
            fail("ledger_integrity_failed", "Saved accounting records could not be verified; no new assessment report can be created.", 503, "read")
        try:
            digest = assessment_target(run, body.target_type, body.option_id, body.requirement_id)
        except ClaimRejected as error:
            fail("assessment_scope_invalid", str(error))
        if digest != body.target_hash:
            fail("assessment_target_changed", "The exact option or requirement inputs changed")
        evidence = _evidence(session, run)
        selected = set(body.reference_ids)
        if len(selected) != len(body.reference_ids) or not selected <= evidence.keys():
            fail("assessment_reference_invalid", "Use unique evidence identities from this exact run")
        options_by_passage = passage_options(session, run, evidence)
        if not selected <= attestation_scope(options_by_passage, body.option_id):
            fail("attestation_reference_out_of_scope", "Cite only this option's own passages or passages tied to no option; "
                 "another option's passage cannot support it", 422)
        brief = run.configuration.get("resolved_brief", run.input_snapshot)
        recorded_at = utcnow()
        today = recorded_at.astimezone(ZoneInfo(brief.get("timezone", "America/Phoenix"))).date()
        if body.valid_until is not None and body.valid_until < today:
            fail("assessment_expired", "An expired attestation cannot establish current support")
        if body.target_type == "option_costs":
            option = next(item for item in brief["options"] if item["id"] == body.option_id)
            required = _cost_sources(option)
            if body.result != "supported" or not required or not required <= selected:
                fail("assessment_cost_incomplete", "Cite every required cost source for the selected option")
            expiry = assessment_expiry(brief, body.target_type, body.option_id, selected, None)
            expired = expiry is not None and expiry < today.isoformat()
        elif body.result == "supported":
            fail("assessment_result_invalid", "A requirement needs pass, fail, unknown or not applicable")
        else:
            expired = not selected <= _requirement_sources(options_by_passage, body.option_id, brief, today)
        if expired:
            fail("assessment_quote_expired", "Create a follow-up with current quotes before attesting their terms")
        records = deepcopy(run.configuration.get("evidence_assessments", []))
        if len(records) >= MAX_ASSESSMENTS:
            fail("assessment_limit", "This run reached its immutable assessment limit; use a linked follow-up")
        previous = next((item for item in reversed(records) if (item["target_type"], item["option_id"], item.get("requirement_id")) == (body.target_type, body.option_id, body.requirement_id)), None)
        value = ScopedAssessment.model_validate({**body.model_dump(mode="json", exclude={"command_id", "expected_run_version"}),
            "id": new_id("assessment"), "evidence_hashes": {ref: evidence[ref]["sha256"] for ref in body.reference_ids},
            "actor_id": owner, "run_id": run.id, "recorded_at": recorded_at, "supersedes_id": previous["id"] if previous else None}).model_dump(mode="json")
        records.append(value)
        run.configuration = {**run.configuration, "evidence_assessments": records, "assessment_policy_version": "scoped_user_attestation_v1"}
        append_event(session, run, "evidence.attestation_recorded", {"assessment": value})
        previous_report = latest_report(session, run)
        if previous_report:
            old = read_runtime_report(session, previous_report)
            steps = list(session.scalars(select(Step).where(Step.run_id == run.id).order_by(Step.created_at, Step.id)))
            parent = session.get(Run, run.parent_run_id) if run.parent_run_id else None
            parent_row = latest_report(session, parent) if parent and (parent.owner_id, parent.meeting_id) == (run.owner_id, run.meeting_id) else None
            # The parent's report is read through the same verified reader as every other saved report, never from its
            # raw row (persistence-schema-5). One that no longer verifies is reported unavailable, as at finalization.
            parent_report, parent_report_unavailable = None, False
            if parent_row is not None:
                try:
                    parent_report = read_runtime_report(session, parent_row)
                except UnreadableReport:
                    parent_report_unavailable = True
            report_id, version = new_id("report"), run.report_version + 1
            report = build_report(run, steps, status=run.status, stop_reason=run.stop_reason or "scoped_attestation", report_id=report_id,
                version=version, usage=old["usage"], evidence=list(evidence.values()), claims=claim_packet(session, run), published_at=recorded_at,
                parent_report=parent_report, parent_report_id=old.get("parent_report_id") if parent_report_unavailable else None,
                parent_report_unavailable=parent_report_unavailable, parent_brief=parent.input_snapshot if parent_row else None)
            content_sha256 = integrity.digest(report)
            row = ReportVersion(id=report_id, run_id=run.id, version=version, event_cutoff=run.event_sequence + 1, content=report, content_sha256=content_sha256, created_at=recorded_at)
            session.add(row)
            run.report_version = version
            published = append_event(session, run, "report.reassessed", {"report_id": report_id, "version": version, "assessment_id": value["id"], "inference_requests": 0, "content_sha256": content_sha256})
            integrity.seal_report_version(session, row, event=published)
        run.version += 1
        result = assessment_view(session, run, now=recorded_at)
        result["report_version"] = run.report_version
        command_commit(session, request, owner, body.command_id, "attest_inputs", result, resource_id=run.id, meeting_id=run.meeting_id, status_code=201)
        return result
