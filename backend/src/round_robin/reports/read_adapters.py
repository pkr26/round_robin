"""Deterministic read adaptation; never rewrites a saved report's original bytes.

A saved report is read as it was published (exports-read-adapters-3; docs/adr/0012). Its seal is checked first
(reports/integrity.py): the stored bytes, the journal event that published them, the evidence they cite and every
contribution committed by the report's cutoff. Then only structure, references and arithmetic are re-checked. The
decision rules of the policy the report was published under (its readiness, its cost ranking, which obligations a
contribution opens and how their statuses follow) were checked when it was published and are never re-derived with
today's code, so a later rule change cannot make a saved report unreadable.
"""
import logging
import math
from collections import Counter, defaultdict
from copy import deepcopy

from round_robin.database.models import Attempt, Event, EvidenceRecord, Run, Step
from round_robin.reports import integrity
from round_robin.schemas.discussion import ScopedAssessment
from round_robin.schemas.runtime import RuntimeDecisionReport
from round_robin.schemas.views import StoredEvidence
from sqlalchemy import select

logger = logging.getLogger(__name__)


class UnreadableReport(ValueError):
    """A saved report failed safe adaptation; private validation inputs stay local."""


def _redacted_partial(content) -> bool:
    """An intentionally redacted, fail-closed recovery report: it presents and interprets no saved contribution."""
    return bool(isinstance(content, dict) and not content.get("issues") and content.get("readiness") is None
        and content.get("recommendation") is None and not content.get("comparison")
        and content.get("execution_status") in {"failed", "cancelled"}
        and content.get("readiness_dimensions") is None
        and not any(content.get("decision_insights", {}).get(key) for key in ("tied_lowest_cost_option_ids", "failed_option_ids", "cost_comparison_blocker", "cost_frontier_option_ids", "dominated_option_ids", "unresolved_option_ids", "sensitivity", "preference_order"))
        and not content.get("calculations") and not content.get("claim_ids")
        and not content.get("essential_dependencies") and not content.get("evidence_assessments")
        and content.get("assessment", {}).get("synthesis_valid") is False
        and content.get("assessment", {}).get("audit_succeeded") is False
        and "Saved contribution and issue details were not assessed for this partial report." in content.get("main_reasons", []))


def verify_saved_report(session, row) -> None:
    """Check a saved report version's seal, its journal event and the contributions it rests on, before anything else.

    Any mismatch is ``report_integrity_failed``: the report, or a contribution committed by its cutoff, is not the one
    that was published (persistence-schema-5). A redacted fail-closed report rests on no contribution, so a damaged one
    never hides it (ADR 0003). The reason goes to the operator's log, never to the reader.
    """
    try:
        integrity.verify_report_version(session, row)
        if not _redacted_partial(row.content):
            integrity.verify_committed(session, row.run_id, row.event_cutoff)
    except (integrity.IntegrityFailure, ValueError, TypeError, AttributeError, KeyError, RecursionError) as failure:
        reason = str(failure) if isinstance(failure, integrity.IntegrityFailure) else "unreadable_seal_inputs"
        logger.warning("Saved report %s of run %s failed its integrity check (%s)", getattr(row, "id", None), getattr(row, "run_id", None), reason)
        raise UnreadableReport(integrity.INTEGRITY_FAILED) from None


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


def verify_report_journal(session, row, run, content, committed):
    """Cross-check a sealed report's discussion ledger with its saved journal and contributions at its cutoff.

    Only structure and references: every issue comes from a contribution committed by the cutoff, each of its events is
    the journal's own record in journal order, the journal is represented in full, and every objection response a
    contribution made is accounted for. Which obligations a contribution opens, their severity and how a status follows
    from its events are decision rules of the policy the report was published under; they were checked at publication
    and are not re-derived with today's code (exports-read-adapters-3). Each explicit check raises ValueError with a short
    code that names it and carries no saved content (a reference that resolves to nothing fails as a KeyError), and the
    reader turns every failure into the same UnreadableReport.
    """
    journal_rows = list(session.scalars(select(Event).where(
        Event.run_id == row.run_id, Event.sequence <= row.event_cutoff,
        Event.event_type == "discussion.obligation_recorded").order_by(Event.sequence)))
    if not journal_rows and not (isinstance(run.configuration, dict) and run.configuration.get("discussion_policy_version") == "scoped_obligations_v1"):
        return  # A run from before the journal existed has no durable obligation history.
    # Intentionally redacted, fail-closed recovery reports contain no issue details.
    if _redacted_partial(content):
        return
    journal = {}
    for recorded in journal_rows:
        payload = recorded.payload
        key = (payload["objection_id"], payload["event"]["id"])
        if key in journal:
            raise ValueError("journal_record_duplicated")
        journal[key] = (recorded.sequence, payload["event"])
    steps = {step.id: step for step in session.scalars(select(Step).where(Step.run_id == row.run_id, Step.id.in_(committed)))}
    if set(steps) != committed:
        # read_runtime_report never gets here with a step missing: the seal check of the contributions committed by the
        # cutoff (integrity.verify_committed) refuses it first. The check stays for any other caller.
        raise ValueError("committed_step_missing")
    if any(
        step.status != "succeeded"
        or not isinstance(step.result_json, dict)
        or not isinstance(step.result_json.get("output"), dict)
        for step in steps.values()
    ):
        raise ValueError("committed_step_invalid")
    attempt_ids = {step.result_json.get("attempt_id") for step in steps.values()
                   if isinstance(step.result_json, dict) and step.result_json.get("attempt_id")}
    attempts = {attempt.id: attempt for attempt in session.scalars(
        select(Attempt).where(Attempt.run_id == row.run_id, Attempt.id.in_(attempt_ids)))}
    for step in steps.values():  # each one succeeded, with a dict result and output (checked above)
        attempt_id = step.result_json.get("attempt_id")
        if attempt_id:
            attempt = attempts.get(attempt_id)
            if (attempt is None or attempt.step_id != step.id or attempt.provider != step.provider
                or attempt.status != "succeeded" or attempt.response_json != step.result_json
                or attempt.request_json.get("stage") != step.stage
                or attempt.request_json.get("role") != step.role_slot_id):
                raise ValueError("attempt_mismatch")
    issues = content.get("issues", [])
    if len({item["id"] for item in issues}) != len(issues):
        raise ValueError("issue_duplicated")
    represented = set()
    for issue in issues:
        source = steps[issue["source_step_id"]]
        if (issue["source_provider"], issue["source_stage"]) != (source.provider, source.stage):
            raise ValueError("issue_source_mismatch")
        previous_sequence = -1
        for item in issue["events"]:
            key = (issue["id"], item["id"])
            if key in represented:
                raise ValueError("issue_event_duplicated")
            represented.add(key)
            sequence, event = journal[key]
            actual = steps[item["step_id"]]
            if (item != event or sequence <= previous_sequence or actual.status != "succeeded"
                or (actual.provider, actual.stage) != (item["provider"], item["stage"])):
                raise ValueError("issue_event_mismatch")
            previous_sequence = sequence
    if represented != set(journal):
        raise ValueError("journal_unrepresented")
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
        raise ValueError("response_unaccounted")
    for key, requested in responses.items():
        actual = represented_responses[key]
        if (sum(actual.values()) != sum(requested.values())
            or set(requested) - {"answered", "resolved", "withdrawn"}
            or set(actual) - {"answered", "resolved", "withdrawn"}
            or actual["resolved"] > requested["resolved"]
            or actual["withdrawn"] > requested["withdrawn"]):
            raise ValueError("response_count_mismatch")


def read_runtime_report(session, row) -> dict:
    """Read a saved report version as it was published, or raise UnreadableReport.

    Its seal is checked first (``report_integrity_failed``), then its structure, references and arithmetic; its
    policy-derived fields are rendered as stored (module docstring).
    """
    verify_saved_report(session, row)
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
        committed = set()
        for event in session.scalars(select(Event).where(Event.run_id == row.run_id, Event.sequence <= row.event_cutoff, Event.event_type == "content.committed")):
            if not isinstance(event.payload, dict):
                raise UnreadableReport("Committed evidence scope has an invalid event payload")
            step_id = event.payload.get("step_id")
            if step_id is not None:
                if not isinstance(step_id, str) or not step_id.strip():
                    raise UnreadableReport("Committed contribution identity must be nonblank text")
                committed.add(step_id)
        # Earlier runtime reports did not serialize their identity scope. Rebuild
        # those fields from their original committed cutoff, not later run outputs.
        content.setdefault("contribution_ids", sorted(committed))
        if not set(content["evidence_ids"]) <= {item.id for item in evidence} or not set(content["contribution_ids"]) <= committed:
            raise UnreadableReport("Saved report references were not committed within its run and cutoff")
        run = session.get(Run, row.run_id)
        if run is None:
            raise UnreadableReport("Saved report owning run is unavailable")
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
        verify_report_journal(session, row, run, content, committed)
        # A read context: structure, references and arithmetic only, never the publication policy (schemas/runtime.py).
        report = RuntimeDecisionReport.model_validate(content, context={"run_id": row.run_id, "allowed_evidence_ids": content["evidence_ids"], "allowed_contribution_ids": content["contribution_ids"], "allowed_claim_ids": content["claim_ids"]})
        if report.evidence_assessments:
            receipts = {}
            for payload in session.scalars(select(Event.payload).where(Event.run_id == row.run_id,
                    Event.sequence <= row.event_cutoff, Event.event_type == "evidence.attestation_recorded")):
                receipt = ScopedAssessment.model_validate(payload["assessment"])
                if receipt.id in receipts:
                    raise ValueError("attestation_receipt_duplicated")
                receipts[receipt.id] = receipt
            for assessment in report.evidence_assessments:
                if (assessment.actor_id != run.owner_id or receipts.get(assessment.id) != assessment
                        or any(scoped_records[ref].sha256 != digest for ref, digest in assessment.evidence_hashes.items())):
                    raise ValueError("attestation_mismatch")
        return report.model_dump(mode="json")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise UnreadableReport("Saved report could not be safely read at its original version and cutoff") from None


def read_council_report(session, row) -> dict:
    """Read a council run's saved report version (orchestration/council.py KIND) as it was published, or raise
    UnreadableReport: its seal and the contributions committed by its cutoff are checked first (verify_saved_report),
    then its kind and its identity, version and cutoff against its row, and then each contribution that its
    computed_from_step_ids names, a list of distinct step IDs of the run, against the run's journal (reports/integrity.py
    verify_contributions); the log names the report, the run and why, when one of them does not verify."""
    from round_robin.orchestration.council import KIND
    verify_saved_report(session, row)
    content = row.content
    if not isinstance(content, dict) or content.get("kind") != KIND or any(content.get(key) != getattr(row, key) for key in ("id", "run_id", "version", "event_cutoff")):
        raise UnreadableReport("Saved council report identity, version and cutoff must match its immutable record")
    named = content.get("computed_from_step_ids")
    if type(named) is not list or not all(type(item) is str for item in named):
        raise UnreadableReport(integrity.INTEGRITY_FAILED)
    try:
        # One step for each name: a name repeated, missing or of another run finds fewer steps than names.
        steps = list(session.scalars(select(Step).where(Step.run_id == row.run_id, Step.id.in_(sorted(named)))))
        if len(steps) != len(named):
            raise integrity.IntegrityFailure("committed_step_missing")
        integrity.verify_contributions(session, row.run_id, steps)
    except (ValueError, TypeError, RecursionError) as failure:
        # A contribution that does not verify (IntegrityFailure, a ValueError), or a stored value of its step that does
        # not decode as it is read.
        reason = str(failure) if isinstance(failure, integrity.IntegrityFailure) else type(failure).__name__
        logger.warning("Saved council report %s of run %s names a contribution that does not verify (%s)", row.id, row.run_id, reason)
        raise UnreadableReport(integrity.INTEGRITY_FAILED) from None
    try:
        return deepcopy(content)
    except RecursionError:
        raise UnreadableReport("Saved council report nesting exceeds supported limits") from None
