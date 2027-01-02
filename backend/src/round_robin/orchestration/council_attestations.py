"""An owner's attestations on a finished council meeting (IMPROVEMENT_PLAN 2.7, 2.8 rules 1b and 6, and 2.10; docs/adr/0031).

``attest`` takes the owner's verdict on one option and criterion, or takes a standing one back (``unknown``), and computes the
decision again from the advisers' stored answers and the verdicts that stand, asking no model. The decision and its report are
stored as new versions beside the earlier ones; the run's status, stop reason, steps and money stay as they are. ``page`` gives
what the owner can attest and what the owner has attested.

AttestationRefused says why an attestation is not taken. Any other error of the two calls that api/council_views.py UNREADABLE
names means that the run's stored state does not decode or does not fit together. Either way nothing may be committed.

A later version is built only from what a seal or a checked hash covers:

- the Frame and the evidence pack come from the frozen brief and the text of the files the run was given, whose SHA-256 the
  run's manifest holds (orchestration/council_store.py ``run_documents``); they must fit the stored frame rows and give each
  succeeded opening the packet that its step's hash names (orchestration/council.py ``compile_board``);
- the advisers' positions, verdicts and unknowns come from the Board, whose hash must be the newest record's, and their quotes
  from the sealed openings;
- what the report says of the run and its seats (``CARRIED``) and the meeting's day (``recorded_on``) come from the newest
  report, whose seal is checked first;
- the protocol is the run's pin, which must be the record's.

The decision is valued on the day of the attestation in the Frame's timezone, and an undated quote's freshness window still runs
from the meeting's day.
"""

from __future__ import annotations

from datetime import date, datetime
import hashlib
from zoneinfo import ZoneInfo

from sqlalchemy import select

from round_robin.database.models import ReportVersion
from round_robin.database.services import append_event, canonical_hash, new_id
from round_robin.decision.readiness import expired_sources, frame_quote_lines
from round_robin.deliberation.eliminate import cost_checks
from round_robin.deliberation.minutes import published
from round_robin.domain.frame import Criterion, Frame, FrameOption
from round_robin.reports.read_adapters import read_council_report
from round_robin.schemas.discussion import MAX_ASSESSMENTS, ScopedAssessment, ScopedAssessmentCommand

from .council import _store_decision, _store_report, _verified, compile_board
from .council_store import ATTESTED, CouncilRunState, CouncilStateError, _cell, _limit, _lines, decision_rows, owner_attestations, standing
from .policies import FENCES

__all__ = ["REFUSALS", "AttestationRefused", "attest", "page"]

COSTS, REQUIREMENT = "option_costs", "requirement"
#: The results that each target takes; ``unknown`` takes back the verdict that stands.
RESULTS = {COSTS: ("supported", "unknown"), REQUIREMENT: ("pass", "fail", "not_applicable", "unknown")}
#: What a later report repeats of the newest one, and why its minutes are the template.
CARRIED = ("simulated", "execution_status", "stop_reason", "seats", "single_position")
REASSESSED, WHY = "report.reassessed", "owner_attestation"
#: Why an attestation is not taken, by code, in the owner's words.
REFUSALS = {
    "council_run_fenced": "A check of this meeting's saved records failed, so its decision is not computed again",
    "assessment_no_decision": "This meeting ended without a published decision, so there is nothing to attest",
    "assessment_scope_invalid": "Name one option of this meeting and one of its criteria; costs need a budget, an option with quote lines and no criterion",
    "assessment_target_changed": "The exact option or requirement inputs changed",
    "assessment_reference_invalid": "Cite each passage once, by its handle in this meeting's evidence",
    "attestation_reference_out_of_scope": "Cite this option's own passages or your own facts, or nothing: another option's passage cannot support it, and a file that "
                                          "is not tied to an option cannot be cited yet",
    "assessment_expired": "An expired attestation cannot establish current support",
    "assessment_result_invalid": "A requirement takes pass, fail, not applicable or unknown, and complete costs take supported or unknown",
    "assessment_cost_incomplete": "Costs can be confirmed only while the calculation puts them within the budget",
    "assessment_quote_expired": "This option's cited quote has expired; cite a current passage or none",
    "assessment_nothing_to_withdraw": "No verdict of yours stands here, so there is nothing to take back",
    "assessment_limit": "This run reached its immutable assessment limit; use a linked follow-up",
}
NOTICE = ("Your verdict settles the option on that criterion, and the decision is computed again from it without asking the advisers. It is your own word: "
          "it does not establish independent supplier verification or model accuracy. You may cite passages of that option and your own facts, or nothing; a file "
          "that is not tied to an option cannot be cited yet.")


class AttestationRefused(Exception):
    """An attestation that is not taken: ``code`` is a key of REFUSALS, and ``message`` its words with ``detail``, if any. It is
    no ValueError, so no reader of damaged state takes it for one."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code, self.message = code, REFUSALS[code] + (f": {detail}" if detail else "")


def _today(frame: Frame, now: datetime) -> date:
    return now.astimezone(ZoneInfo(frame.timezone)).date()


# --- what the owner can attest --------------------------------------------------------------------------------------------


def _target_hash(frame: Frame, kind: str, option: FrameOption, criterion: Criterion | None) -> str:
    """The exact inputs of a target. The option's quote lines are among them, so an attestation of its costs is bound to them
    without a citation."""
    asked = None if criterion is None else [criterion.id, criterion.label, criterion.must_have, *_limit(criterion)]
    return canonical_hash([kind, option.id, option.label, option.role, _lines(option), asked, frame.currency, frame.horizon_months, frame.timezone])


def _expired(state: CouncilRunState, option: str, today: date) -> frozenset[str]:
    """The items of the option's own quote that hold an expired line."""
    lapsed = expired_sources([line for line in frame_quote_lines(state.frame) if line.option_id == option], today)
    return frozenset(item.handle for item in state.pack.items if item.origin == "quote_lines" and item.party == option
                     and not lapsed.isdisjoint(state.pack.cell_handles(state.frame, (item.handle,))))


def _targets(state: CouncilRunState, today: date) -> list[dict]:
    """For each option, its costs when the Frame has a budget and the option has quote lines, then each criterion, each with the
    passages that may support it."""
    frame, found = state.frame, []

    def target(kind: str, option: FrameOption, criterion: Criterion | None, label: str, items: list) -> dict:
        return {"target_type": kind, "option_id": option.id, "requirement_id": None if criterion is None else criterion.id,
                "target_hash": _target_hash(frame, kind, option, criterion), "label": f"{option.label}: {label}", "reference_ids": [item.handle for item in items]}

    for option in frame.options:
        expired = _expired(state, option.id, today)
        items = [item for item in state.pack.items if item.origin != "calculation" and item.binds(option.id) and item.handle not in expired]
        if frame.budget is not None and option.priced:
            found.append(target(COSTS, option, None, f"every cost is listed, and the total meets “{frame.budget.label}”",
                                [item for item in items if item.origin == "quote_lines"]))
        found += [target(REQUIREMENT, option, criterion, criterion.label, items) for criterion in frame.criteria]
    return found


def page(session, run, *, now: datetime) -> dict:
    """The attestations of ``run``, a council run, as api/assessments.py shows them: each receipt, those that stand, and the targets
    of the day ``now`` falls on. One whose valid-through date has passed still stands, because it still holds its cell."""
    state = CouncilRunState.load(session, run)
    receipts = owner_attestations(session, run.id)
    return {"items": [item.model_dump(mode="json") for item in receipts],
            "current_items": [item.model_dump(mode="json") for item in standing(state.frame, receipts).values()],
            "targets": _targets(state, _today(state.frame, now)), "run_version": run.version, "scope_notice": NOTICE}


# --- one attestation --------------------------------------------------------------------------------------------------------


def _checked_report(session, state: CouncilRunState, row: ReportVersion) -> dict:
    """The newest report, once what is stored verifies: the newest decision as it does before a publication, the run's pin against
    that decision's, and the report's seal and record hash; CouncilStateError otherwise. Its stop reason can still fence the run,
    because a seat's stored request that no longer matched ends a meeting with that reason and no flag."""
    record, _ = _verified(session, state)
    report = read_council_report(session, row)
    if dict(state.spec.pin) != record.body()["spec"] or report.get("record_sha256") != record.record_sha256:
        raise CouncilStateError("The run's pin, its stored decision and its newest report do not fit together")
    if report["stop_reason"] in FENCES:
        raise AttestationRefused("council_run_fenced")
    return report


def _check_target(frame: Frame, command: ScopedAssessmentCommand) -> None:
    costs = command.target_type == COSTS
    option = next((item for item in frame.options if item.id == command.option_id), None)
    criterion = next((item for item in frame.criteria if item.id == command.requirement_id), None)
    if option is None or (command.requirement_id is not None or frame.budget is None or not option.priced if costs else criterion is None):
        raise AttestationRefused("assessment_scope_invalid")
    if command.target_hash != _target_hash(frame, command.target_type, option, criterion):
        raise AttestationRefused("assessment_target_changed")


def _cited(state: CouncilRunState, command: ScopedAssessmentCommand) -> dict[str, str]:
    """The SHA-256 of each cited passage's text, by its handle."""
    items, named = {item.handle: item for item in state.pack.items}, command.reference_ids
    if len(set(named)) != len(named) or not set(named) <= items.keys():
        raise AttestationRefused("assessment_reference_invalid")
    if not all(items[handle].binds(command.option_id) for handle in named):
        raise AttestationRefused("attestation_reference_out_of_scope")
    return {handle: hashlib.sha256(items[handle].text.encode("utf-8")).hexdigest() for handle in named}


def _check_result(state: CouncilRunState, command: ScopedAssessmentCommand, today: date) -> None:
    if command.valid_until is not None and command.valid_until < today:
        raise AttestationRefused("assessment_expired")
    if command.result not in RESULTS[command.target_type]:
        raise AttestationRefused("assessment_result_invalid")
    if command.target_type == COSTS and command.result == "supported":
        check = cost_checks(state.frame, today)[command.option_id]
        if check.status != "pass":
            raise AttestationRefused("assessment_cost_incomplete", check.reason)
    if not _expired(state, command.option_id, today).isdisjoint(command.reference_ids):
        raise AttestationRefused("assessment_quote_expired")


def _receipt(state: CouncilRunState, run, command: ScopedAssessmentCommand, receipts: list[ScopedAssessment], now: datetime) -> ScopedAssessment:
    """The receipt of ``command``, which follows ``receipts`` in the run's journal; AttestationRefused when it is not taken."""
    _check_target(state.frame, command)
    hashes, cell = _cited(state, command), _cell(state.frame, command)
    _check_result(state, command, _today(state.frame, now))
    if command.result == "unknown" and cell not in standing(state.frame, receipts):
        raise AttestationRefused("assessment_nothing_to_withdraw")
    if len(receipts) >= MAX_ASSESSMENTS:
        raise AttestationRefused("assessment_limit")
    before = next((item.id for item in reversed(receipts) if _cell(state.frame, item) == cell), None)
    return ScopedAssessment.model_validate({**command.model_dump(mode="json", exclude={"command_id", "expected_run_version"}), "id": new_id("assessment"),
                                            "evidence_hashes": hashes, "actor_id": run.owner_id, "run_id": run.id, "recorded_at": now, "supersedes_id": before})


def attest(session, run, command: ScopedAssessmentCommand, *, now: datetime) -> None:
    """Take ``command`` on ``run`` at ``now`` (see the module's docstring). ``run`` is a locked council run that has ended and that
    neither a flag (orchestration/policies.py ``fenced``) nor its ledger fences."""
    newest = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run.id).order_by(ReportVersion.version.desc()).limit(1))
    if newest is None:
        raise AttestationRefused("assessment_no_decision")
    state = CouncilRunState.load(session, run)
    report = _checked_report(session, state, newest)
    receipt = _receipt(state, run, command, owner_attestations(session, run.id), now)
    append_event(session, run, ATTESTED, {"assessment": receipt.model_dump(mode="json")})
    session.flush()
    decided, _ = decision_rows(session, run.id)
    # A first version is valued on the meeting's day, and every later one keeps that day as recorded_on.
    recorded_on = report.get("recorded_on", report["valuation_date"])
    record = _store_decision(session, run, state, compile_board(session, state), version=decided.version + 1, day=_today(state.frame, now),
                             recorded_on=date.fromisoformat(recorded_on))
    _store_report(session, run, record, version=report["version"] + 1, facts={**{name: report[name] for name in CARRIED}, "recorded_on": recorded_on},
                  minutes=published(record, chosen=None, why=WHY, clerk=None), event=REASSESSED, more={"assessment_id": receipt.id, "inference_requests": 0})
    run.version += 1
