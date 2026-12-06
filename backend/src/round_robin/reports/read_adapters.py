"""Deterministic read adaptation; never rewrites a saved report's original bytes."""
import math
from collections import Counter, defaultdict
from copy import deepcopy

from round_robin.database.models import Attempt, Event, EvidenceRecord, Run, Step
from round_robin.database.record_integrity import verify_report_integrity
from round_robin.reports.legacy_policy import openings as legacy_openings
from round_robin.schemas.discussion import ScopedAssessment
from round_robin.schemas.runtime import RuntimeDecisionReport
from round_robin.schemas.views import StoredEvidence
from sqlalchemy import select
from round_robin.errors import RoundRobinError
from round_robin.research.claims import ClaimRejected


class UnreadableReport(RoundRobinError):
    """A saved report failed safe adaptation; private validation inputs stay local."""


def _validate_finite_numbers(value):
    """Reject non-JSON numbers before JSON-mode serialization can erase them."""
    pending = [value]
    seen = set()
    while pending:
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise UnreadableReport("Saved report contains an invalid numeric value")
        if isinstance(item, (dict, list)) and id(item) not in seen:
            seen.add(id(item))
            pending.extend(item.values() if isinstance(item, dict) else item)


def read_stored_evidence(row, *, run_id: str, owner_id: str, meeting_id: str) -> dict:
    """Bind the exact typed excerpt to its authoritative row and caller scope."""
    try:
        content = StoredEvidence.model_validate(deepcopy(row.content))
        if (row.run_id, row.owner_id, row.meeting_id) != (run_id, owner_id, meeting_id):
            raise ValueError("Stored evidence row is outside its owning scope")
        if (content.id, content.run_id, content.owner_id, content.sha256) != (row.id, row.run_id, row.owner_id, row.sha256):
            raise ValueError("Stored evidence identity or hash differs from its immutable row")
        return content.model_dump(mode="json", exclude_unset=True)
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise UnreadableReport("Stored evidence could not be safely read in its original scope; its record is preserved for review") from None


def _legacy_journal_steps(session, row, committed):
    steps = {step.id: step for step in session.scalars(select(Step).where(Step.run_id == row.run_id, Step.id.in_(committed)))}
    if steps.keys() != committed.keys() or any(
        step.status != "succeeded"
        or not isinstance(step.result_json, dict)
        or not isinstance(step.result_json.get("output"), dict)
        for step in steps.values()
    ):
        raise ValueError
    attempt_ids = {step.result_json["attempt_id"] for step in steps.values() if step.result_json.get("attempt_id")}
    attempts = {attempt.id: attempt for attempt in session.scalars(
        select(Attempt).where(Attempt.run_id == row.run_id, Attempt.id.in_(attempt_ids)))}
    for step in steps.values():
        attempt_id = step.result_json.get("attempt_id")
        if attempt_id:
            attempt = attempts.get(attempt_id)
            if (attempt is None or attempt.step_id != step.id or attempt.provider != step.provider
                or attempt.status != "succeeded" or attempt.response_json != step.result_json
                or attempt.request_json.get("stage") != step.stage
                or attempt.request_json.get("role") != step.role_slot_id):
                raise ValueError
    return steps


def verify_report_journal(session, row, run, content, committed, *, authenticated):
    """Check journal-backed reports at their saved cutoff, never the live ledger."""
    journal_rows = list(session.scalars(select(Event).where(
        Event.run_id == row.run_id, Event.sequence <= row.event_cutoff,
        Event.event_type == "discussion.obligation_recorded").order_by(Event.sequence)))
    if any(type(event.sequence) is not int or not 1 <= event.sequence <= row.event_cutoff
           for event in journal_rows):
        raise ValueError("Saved journal entry has an invalid sequence")
    if not journal_rows and not authenticated:
        return  # Pre-journal reports have no durable event history.
    # Intentionally redacted, fail-closed recovery reports contain no issue details.
    if (not content.get("issues") and content.get("readiness") is None
        and content.get("recommendation") is None and not content.get("comparison")
        and (content.get("execution_status") in {"failed", "cancelled"}
            or (content.get("execution_status") == "completed_with_limitations"
                and content.get("stop_reason") == "evidence_integrity_failed"
                and content.get("evidence_ids") == []
                and "Stored evidence could not be validated and is unavailable in this report."
                    in content.get("main_reasons", [])))
        and content.get("readiness_dimensions") is None
        and not any(content.get("decision_insights", {}).get(key) for key in ("tied_lowest_cost_option_ids", "failed_option_ids", "cost_comparison_blocker", "cost_frontier_option_ids", "dominated_option_ids", "unresolved_option_ids", "sensitivity", "preference_order"))
        and not content.get("calculations") and not content.get("claim_ids")
        and not content.get("essential_dependencies") and not content.get("evidence_assessments")
        and content.get("assessment", {}).get("synthesis_valid") is False
        and content.get("assessment", {}).get("audit_succeeded") is False
        and "Saved contribution and issue details were not assessed for this partial report." in content.get("main_reasons", [])):
        return
    journal = {}
    for recorded in journal_rows:
        payload = recorded.payload
        key = (payload["objection_id"], payload["event"]["id"])
        if key in journal:
            raise ValueError
        journal[key] = (recorded.sequence, payload["event"])
    issues = content.get("issues", [])
    if not journal_rows:
        if any("result_sha256" in committed[event["step_id"]] for issue in issues for event in issue["events"]):
            raise ValueError
        return
    issue_ids = {item["id"] for item in issues}
    if len(issue_ids) != len(issues):
        raise ValueError
    expected = {}
    steps = {}
    if not authenticated:
        steps = _legacy_journal_steps(session, row, committed)
        for step in steps.values():
            for opening in legacy_openings(run, step, step.result_json["output"]):
                if opening["id"] in expected:
                    raise ValueError
                expected[opening["id"]] = (step, opening)
        if set(expected) != issue_ids:
            raise ValueError
    represented = set()
    for issue in issues:
        source = (issue["source_provider"], issue["source_stage"])
        source_step_id = issue["source_step_id"]
        if authenticated:
            receipt = committed[source_step_id]
            events = issue["events"]
            if (source != (receipt.get("provider", source[0]), receipt.get("stage", source[1]))
                or not events or events[0]["disposition"] != "opened" or events[0]["step_id"] != source_step_id
                or events[0]["response"] != issue["concern"] or events[0]["reference_ids"] != issue.get("reference_ids", [])
                or any(event["disposition"] == "opened" for event in events[1:])):
                raise ValueError
        else:
            step, opening = expected[issue["id"]]
            if source_step_id != step.id or source != (step.provider, step.stage):
                raise ValueError
            for key in ("concern", "severity", "origin", "target_reference_id", "option_id", "requirement_id", "reference_ids"):
                if issue.get(key, [] if key == "reference_ids" else None) != opening.get(key, [] if key == "reference_ids" else None):
                    raise ValueError
        previous_sequence = -1
        for item in issue["events"]:
            key = (issue["id"], item["id"])
            if key in represented:
                raise ValueError
            represented.add(key)
            sequence, event = journal[key]
            attribution = (item["provider"], item["stage"])
            if authenticated:
                receipt = committed[item["step_id"]]
                expected_attribution = (receipt.get("provider", attribution[0]), receipt.get("stage", attribution[1]))
            else:
                step = steps[item["step_id"]]
                expected_attribution = (step.provider, step.stage)
            if item != event or sequence <= previous_sequence or attribution != expected_attribution:
                raise ValueError
            previous_sequence = sequence
        events = issue["events"]
        status = issue["status"]
        if status == "answered_pending_review" and (not events or events[-1]["disposition"] != "answered"):
            raise ValueError
        if status in {"resolved", "withdrawn"}:
            if not events or events[-1]["disposition"] != status or not events[-1]["reference_ids"]:
                raise ValueError
            final = events[-1]
            if status == "withdrawn" and final["provider"] != issue["source_provider"]:
                raise ValueError
            if status == "resolved" and (final["stage"] != "audit" or not any(
                event["disposition"] == "answered" and event["provider"] != final["provider"]
                and event["input_hash"] == final["input_hash"] for event in events[:-1])):
                raise ValueError
    if represented != set(journal):
        raise ValueError
    if not authenticated:
        _verify_legacy_objection_responses(steps, issues)
    unresolved = any(issue["severity"] in {"critical", "material"} and issue["status"] in {"open", "answered_pending_review"} for issue in issues)
    if unresolved and (content.get("assessment", {}).get("unresolved_critical_defect") is not True
        or content.get("readiness_dimensions") is not None and content["readiness_dimensions"]["material_objections_resolved"]):
        raise ValueError


def _verify_legacy_objection_responses(steps, issues):
    responses = defaultdict(Counter)
    for step in steps.values():
        for response in step.result_json["output"].get("objection_responses", []):
            key = (step.id, response["objection_id"], response["response"], tuple(response["reference_ids"]))
            responses[key][response["disposition"]] += 1
    represented_responses = defaultdict(Counter)
    for issue in issues:
        for event in issue["events"]:
            if event["disposition"] != "opened":
                key = (event["step_id"], issue["id"], event["response"], tuple(event["reference_ids"]))
                represented_responses[key][event["disposition"]] += 1
    if set(responses) != set(represented_responses):
        raise ValueError
    for key, requested in responses.items():
        actual = represented_responses[key]
        if (sum(actual.values()) != sum(requested.values())
            or set(requested) - {"answered", "resolved", "withdrawn"}
            or set(actual) - {"answered", "resolved", "withdrawn"}
            or actual["resolved"] > requested["resolved"]
            or actual["withdrawn"] > requested["withdrawn"]):
            raise ValueError


def _read_runtime_report(session, row) -> tuple[RuntimeDecisionReport, dict]:
    _validate_finite_numbers(row.content)
    try:
        content = deepcopy(row.content)
    except RecursionError:
        raise UnreadableReport("Saved report nesting exceeds supported limits") from None
    if not isinstance(content, dict) or "simulated" not in content:
        raise UnreadableReport("Unsupported historical runtime report; fictional sample schemas require their own reader")
    if any(content.get(key) != getattr(row, key) for key in ("id", "run_id", "version", "event_cutoff")):
        raise UnreadableReport("Saved report identity, version and cutoff must match its immutable record")
    try:
        run = session.get(Run, row.run_id)
        if run is None:
            raise UnreadableReport("Saved report owning run is unavailable")
        authenticated = verify_report_integrity(session, row, run)
        # Legacy reports omitted this field: recover only bounded identities
        # at the saved cutoff before hydrating any evidence content.
        if "evidence_ids" not in content:
            evidence_ids = list(session.scalars(select(EvidenceRecord.id).where(
                EvidenceRecord.run_id == row.run_id, EvidenceRecord.created_at <= row.created_at
            ).limit(25)))
            content["evidence_ids"] = sorted(evidence_ids)
        evidence_ids = content["evidence_ids"]
        if (not isinstance(evidence_ids, list) or len(evidence_ids) > 24
                or any(not isinstance(identity, str) or len(identity) > 96 for identity in evidence_ids)
                or len(set(evidence_ids)) != len(evidence_ids)):
            raise ValueError("Invalid saved evidence identities")
        evidence = list(session.scalars(select(EvidenceRecord).where(
            EvidenceRecord.run_id == row.run_id, EvidenceRecord.created_at <= row.created_at,
            EvidenceRecord.id.in_(evidence_ids)))) if evidence_ids else []
        committed = {}
        for event in session.scalars(select(Event).where(Event.run_id == row.run_id, Event.sequence <= row.event_cutoff, Event.event_type == "content.committed")):
            if type(event.sequence) is not int or not 1 <= event.sequence <= row.event_cutoff:
                raise ValueError("Saved contribution receipt has an invalid sequence")
            if not isinstance(event.payload, dict):
                raise UnreadableReport("Committed evidence scope has an invalid event payload")
            step_id = event.payload.get("step_id")
            if step_id is not None:
                if not isinstance(step_id, str) or not step_id.strip():
                    raise UnreadableReport("Committed contribution identity must be nonblank text")
                if authenticated and step_id in committed:
                    raise ValueError("Saved contribution has multiple commit events")
                committed[step_id] = event.payload
        # Earlier runtime reports did not serialize their identity scope. Rebuild
        # those fields from their original committed cutoff, not later run outputs.
        content.setdefault("contribution_ids", sorted(committed))
        if not set(content["evidence_ids"]) <= {item.id for item in evidence} or not set(content["contribution_ids"]) <= committed.keys():
            raise UnreadableReport("Saved report references were not committed within its run and cutoff")
        scoped_records = {item.id: item for item in evidence}
        for identity in content["evidence_ids"]:
            read_stored_evidence(scoped_records[identity], run_id=run.id, owner_id=run.owner_id, meeting_id=run.meeting_id)
        from round_robin.database.claim_models import ClaimVersion
        from round_robin.research.reuse import read_claim
        claims = list(session.scalars(select(ClaimVersion).where(ClaimVersion.run_id == row.run_id, ClaimVersion.created_at <= row.created_at)))
        claim_records = {claim.id: claim for claim in claims if claim.step_id is None or claim.step_id in committed}
        content.setdefault("claim_ids", [])
        if not set(content["claim_ids"]) <= set(claim_records):
            raise UnreadableReport("Saved report references claims outside its committed cutoff")
        for identity in content["claim_ids"]:
            read_claim(claim_records[identity], run=run)
        verify_report_journal(session, row, run, content, committed, authenticated=authenticated)
        report = RuntimeDecisionReport.model_validate(content, context={
            "run_id": row.run_id,
            "allowed_evidence_ids": content["evidence_ids"],
            "allowed_contribution_ids": content["contribution_ids"],
            "allowed_claim_ids": content["claim_ids"],
            "saved_report_mode": "authenticated" if authenticated else "legacy",
        })
        if report.evidence_assessments:
            receipts = {}
            for event in session.scalars(select(Event).where(Event.run_id == row.run_id,
                    Event.sequence <= row.event_cutoff, Event.event_type == "evidence.attestation_recorded")):
                if type(event.sequence) is not int or not 1 <= event.sequence <= row.event_cutoff:
                    raise ValueError("Saved assessment receipt has an invalid sequence")
                receipt = ScopedAssessment.model_validate(event.payload["assessment"])
                if receipt.id in receipts:
                    raise ValueError
                receipts[receipt.id] = receipt
            for assessment in report.evidence_assessments:
                if (assessment.actor_id != run.owner_id or receipts.get(assessment.id) != assessment
                        or any(scoped_records[ref].sha256 != digest for ref, digest in assessment.evidence_hashes.items())):
                    raise ValueError
        # Catch serialization limits on nested legacy content before either
        # the JSON API response or an export attempts to expose the report.
        return report, report.model_dump(mode="json")
    except (UnreadableReport, ClaimRejected, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise UnreadableReport("Saved report could not be safely read at its original version and cutoff") from None


def read_runtime_report_model(session, row) -> RuntimeDecisionReport:
    report, _ = _read_runtime_report(session, row)
    return report


def read_runtime_report(session, row) -> dict:
    _, payload = _read_runtime_report(session, row)
    return payload
