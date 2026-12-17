"""A read still refuses a structural forgery once the row passes its seal (x-exports-read-adapters-3-followups).

Since fix #17 the reader checks a saved report's seal before anything else (reports/read_adapters.py
read_runtime_report; docs/adr/0012), so a test that alters a saved report and only expects a refusal is stopped at the
seal and never reaches the check it was written for. The upgrade's backfill seals rows saved before seals existed as
they stand, so the seal does not catch a forgery that a row already held when the upgrade sealed it; the reader's other
checks are what can still refuse it. Each case of test_the_journal_cross_check_refuses_a_resealed_structural_forgery
and of test_a_resealed_report_whose_identity_differs_from_its_row_is_refused alters one thing and reseals what it
altered, as the backfill would (backend/tests/report_seals.py). Those tests, and the tests of a blank committed step and
of the attestation receipts, which add or change only an event that no seal binds, prove that the seal holds and then
that the named check refused the row, by the reason code or the message it raises (reports/read_adapters.py). A
committed step that is missing is refused by the seal check first, so its test calls the cross-check directly; the
publication and schema tests validate the report model directly.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from golden.reports.golden_support import EXPECTED
from round_robin.database.models import Attempt, Event, ReportVersion, Run, Step
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report, verify_report_journal, verify_saved_report
from round_robin.schemas.contributions import DiscussionObjection, ObjectionResponse
from round_robin.schemas.runtime import RuntimeDecisionReport

from backend.tests.test_orchestration import drain, seed
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_report_integrity import api
from backend.tests.test_report_journal_insights_mutation_regressions import _redacted_partial
from report_seals import reseal

GENERIC = "Saved report could not be safely read at its original version and cutoff"
CONCERN = "Installation inclusion needs independent review."


def objection_run(factory) -> str:
    """A simulated meeting with an obligation journal: the OpenAI proposal raises a material objection on a passage,
    and the synthesis and the audit each answer it."""
    class Provider(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            reference = min(request.allowed_reference_ids)
            output = result.output
            if request.stage == "proposal" and self.provider == "openai":
                output = output.model_copy(update={"objections": [DiscussionObjection(alias="new_objection_1", concern=CONCERN, severity="material", reference_ids=[reference])]})
            if request.stage in {"synthesis", "audit"} and request.open_objections:
                output = output.model_copy(update={"objection_responses": [
                    ObjectionResponse(objection_id=item["id"], disposition="answered", response="The supplied passage addresses it.", reference_ids=[reference])
                    for item in request.open_objections if item["severity"] == "material"]})
            return replace(result, output=output)
    run_id = seed(factory)
    drain(factory, {provider: Provider(provider) for provider in ("openai", "anthropic", "google")})
    return run_id


def latest(session, run_id: str) -> ReportVersion:
    return session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))


def alter(factory, run_id: str, change) -> None:
    """Apply ``change(session, row, content)`` to the latest saved report and its run's rows, then reseal the run."""
    with factory.begin() as session:
        row = latest(session, run_id)
        content = deepcopy(row.content)
        change(session, row, content)
        row.content = content
        reseal(session, run_id)


def refusal(factory, run_id: str) -> str:
    """Prove that the latest report's seal holds, then read it and return what refused it: the reason code of the check,
    or the message of a refusal that has one."""
    with factory() as session:
        row = latest(session, run_id)
        verify_saved_report(session, row)
        with pytest.raises(UnreadableReport) as refused:
            read_runtime_report(session, row)
    error = refused.value
    if str(error) == GENERIC:
        error = error.__context__
    return str(error)


def answered(content) -> dict:
    return next(issue for issue in content["issues"] if issue["concern"] == CONCERN)


def response_step(session, run_id: str) -> Step:
    """The synthesis step, whose output answers the objection, and whose attempt keeps the same response."""
    return session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))


def respond(session, step: Step, responses) -> None:
    """Replace a contribution's objection responses, in its result and in its attempt's response alike."""
    result = deepcopy(step.result_json)
    result["output"]["objection_responses"] = responses
    step.result_json = result
    attempt = session.get(Attempt, result["attempt_id"])
    attempt.response_json = deepcopy(result)


# --- reports/read_adapters.py verify_report_journal ---------------------------------------------------------------------

def _duplicate_journal_record(session, row, content):
    recorded = list(session.scalars(select(Event).where(Event.run_id == row.run_id, Event.event_type == "discussion.obligation_recorded").order_by(Event.sequence)))
    recorded[1].payload = deepcopy(recorded[0].payload)


def _fail_a_committed_step(session, row, content):
    session.get(Step, answered(content)["source_step_id"]).status = "failed"


def _unstructure_a_committed_output(session, row, content):
    step = response_step(session, row.run_id)
    step.result_json = {**step.result_json, "output": "no longer a structured output"}


def _change_an_attempt(session, row, content):
    step = response_step(session, row.run_id)
    attempt = session.get(Attempt, step.result_json["attempt_id"])
    attempt.response_json = {**attempt.response_json, "output": {**attempt.response_json["output"], "summary": "Another answer."}}


def _duplicate_an_issue(session, row, content):
    content["issues"].append(deepcopy(answered(content)))


def _move_an_issue_source(field):
    def change(session, row, content):
        issue = answered(content)
        issue[field] = {"source_provider": "google" if issue["source_provider"] != "google" else "anthropic", "source_stage": "audit"}[field]
    return change


def _duplicate_an_issue_event(session, row, content):
    issue = answered(content)
    issue["events"].append(deepcopy(issue["events"][0]))


def _reword_an_issue_event(session, row, content):
    answered(content)["events"][-1]["response"] = "A response no contribution gave."


def _record_an_unrepresented_obligation(session, row, content):
    session.add(Event(id="event_unrepresented", run_id=row.run_id, sequence=-1, event_type="discussion.obligation_recorded",
                      payload={"objection_id": "objection_unrepresented", "event": {"id": "issueevent_unrepresented"}}))


def _add_an_unrepresented_response(session, row, content):
    step = response_step(session, row.run_id)
    responses = step.result_json["output"]["objection_responses"]
    respond(session, step, [*responses, {**responses[0], "response": "A second answer that no issue event records."}])


def _repeat_a_response(session, row, content):
    step = response_step(session, row.run_id)
    responses = step.result_json["output"]["objection_responses"]
    respond(session, step, [*responses, deepcopy(responses[0])])


@pytest.mark.parametrize("change, reason", [
    (_duplicate_journal_record, "journal_record_duplicated"),
    (_fail_a_committed_step, "committed_step_invalid"),
    (_unstructure_a_committed_output, "committed_step_invalid"),
    (_change_an_attempt, "attempt_mismatch"),
    (_duplicate_an_issue, "issue_duplicated"),
    (_move_an_issue_source("source_provider"), "issue_source_mismatch"),
    (_move_an_issue_source("source_stage"), "issue_source_mismatch"),
    (_duplicate_an_issue_event, "issue_event_duplicated"),
    (_reword_an_issue_event, "issue_event_mismatch"),
    (_record_an_unrepresented_obligation, "journal_unrepresented"),
    (_add_an_unrepresented_response, "response_unaccounted"),
    (_repeat_a_response, "response_count_mismatch"),
], ids=lambda value: value if isinstance(value, str) else value.__name__.strip("_"))
def test_the_journal_cross_check_refuses_a_resealed_structural_forgery(factory, change, reason):
    run_id = objection_run(factory)
    with factory() as session:
        assert answered(read_runtime_report(session, latest(session, run_id)))["status"] == "answered_pending_review"
    alter(factory, run_id, change)
    assert refusal(factory, run_id) == reason


def test_the_journal_cross_check_refuses_a_committed_step_that_is_missing(factory):
    """A journal that commits a step the database does not hold. On a read the seal's own check of the committed
    contributions refuses it first (committed_step_missing in integrity), so the cross-check is called directly too."""
    run_id = objection_run(factory)
    with factory.begin() as session:
        cutoff = latest(session, run_id).event_cutoff
        session.add(Event(id="event_missing_step", run_id=run_id, sequence=-1, event_type="content.committed", payload={"step_id": "step_never_saved"}))
    with factory() as session:
        row = latest(session, run_id)
        with pytest.raises(UnreadableReport, match="report_integrity_failed"):
            verify_saved_report(session, row)
        committed = {event.payload["step_id"] for event in session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type == "content.committed", Event.sequence <= cutoff))}
        assert "step_never_saved" in committed
        with pytest.raises(ValueError, match="committed_step_missing"):
            verify_report_journal(session, row, session.get(Run, run_id), deepcopy(row.content), committed)


# --- reports/read_adapters.py read_runtime_report -------------------------------------------------------------------------

@pytest.mark.parametrize("field", ["id", "run_id", "version", "event_cutoff"])
def test_a_resealed_report_whose_identity_differs_from_its_row_is_refused(factory, field):
    run_id = seed(factory)
    drain(factory)

    def change(session, row, content):
        content[field] = {"id": "report_other", "run_id": "run_other", "version": row.version + 1, "event_cutoff": row.event_cutoff + 1}[field]
    alter(factory, run_id, change)
    assert refusal(factory, run_id) == "Saved report identity, version and cutoff must match its immutable record"


def test_a_redacted_report_whose_journal_commits_a_blank_step_is_refused(factory):
    """A redacted fail-closed report rests on no contribution, so its seal check skips them (ADR 0003); the read's own
    scan of the committed contributions still refuses a blank step identity."""
    run_id = _redacted_partial(factory)
    with factory.begin() as session:
        session.add(Event(id="event_blank_step", run_id=run_id, sequence=-1, event_type="content.committed", payload={"step_id": "   "}))
    assert refusal(factory, run_id) == "Committed contribution identity must be nonblank text"


def _attested_run(factory, tmp_path) -> str:
    run_id = seed(factory)
    drain(factory)
    with api(factory, tmp_path) as owner:
        view = owner.get(f"/api/runs/{run_id}/assessments").json()
        target = next(item for item in view["targets"] if item["target_type"] == "option_costs" and item["reference_ids"])
        attested = owner.post(f"/api/runs/{run_id}/assessments", json={
            "command_id": str(uuid4()), "expected_run_version": view["run_version"], "target_type": "option_costs", "option_id": target["option_id"],
            "requirement_id": None, "target_hash": target["target_hash"], "reference_ids": target["reference_ids"], "result": "supported",
            "valid_until": None, "attestation": "I checked every entered cost line against the supplier's own quote."})
    assert attested.status_code == 201, attested.text
    return run_id


def _receipt(session, run_id: str) -> Event:
    return session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "evidence.attestation_recorded"))


def test_an_attested_report_whose_attestation_is_recorded_twice_is_refused(factory, tmp_path):
    run_id = _attested_run(factory, tmp_path)
    with factory() as session:
        assert read_runtime_report(session, latest(session, run_id))["evidence_assessments"]
    with factory.begin() as session:
        session.add(Event(id="event_receipt_copy", run_id=run_id, sequence=-1, event_type="evidence.attestation_recorded", payload=deepcopy(_receipt(session, run_id).payload)))
    assert refusal(factory, run_id) == "attestation_receipt_duplicated"


def test_an_attested_report_whose_attestation_differs_from_its_receipt_is_refused(factory, tmp_path):
    run_id = _attested_run(factory, tmp_path)
    with factory.begin() as session:
        receipt = _receipt(session, run_id)
        payload = deepcopy(receipt.payload)
        payload["assessment"]["attestation"] = "A different statement than the owner ever recorded."
        receipt.payload = payload
    assert refusal(factory, run_id) == "attestation_mismatch"


# --- schemas/runtime.py: the decision rules run at publication, never on a read ------------------------------------------

def _published(factory) -> dict:
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        return read_runtime_report(session, latest(session, run_id))


def _contexts(report: dict) -> tuple[dict, dict]:
    read = {"run_id": report["run_id"], "allowed_evidence_ids": report["evidence_ids"], "allowed_contribution_ids": report["contribution_ids"],
            "allowed_claim_ids": report["claim_ids"]}
    return read, {**read, "publication": True}


def test_publication_refuses_a_cost_ranking_its_options_do_not_give_and_a_read_renders_it_as_stored(factory):
    report = _published(factory)
    read, publication = _contexts(report)
    RuntimeDecisionReport.model_validate(report, context=publication)
    insights = report["decision_insights"]
    assert insights["unresolved_option_ids"], insights
    forged = deepcopy(report)
    forged["decision_insights"]["unresolved_option_ids"] = insights["unresolved_option_ids"][:-1]
    with pytest.raises(ValueError, match="Reported cost comparison must match its options, hard requirements and supporting evidence"):
        RuntimeDecisionReport.model_validate(forged, context=publication)
    assert RuntimeDecisionReport.model_validate(forged, context=read).model_dump(mode="json") == forged


def test_publication_refuses_a_simulated_choice_without_a_unique_comparable_lowest_cost_option(factory):
    report = _published(factory)
    read, publication = _contexts(report)
    assert report["simulated"] and report["decision_insights"]["cost_comparison_blocker"], report["decision_insights"]
    chosen = report["comparison"][0]
    forged = {**deepcopy(report), "readiness": None, "readiness_unavailable_reason": "Readiness was not established.",
              "recommendation": {"option_id": chosen["option_id"], "option_label": chosen["label"], "summary": "Choose it.", "conditions": []}}
    RuntimeDecisionReport.model_validate(forged, context=read)
    with pytest.raises(ValueError, match="A simulated choice requires a unique, comparable lowest-cost option"):
        RuntimeDecisionReport.model_validate(forged, context=publication)


# --- schemas/runtime.py: the structural rules hold on every read ---------------------------------------------------------

def _golden(case: str, run: str, version: int) -> dict:
    return json.loads((EXPECTED / case / run / f"report-v{version}.json").read_bytes())


ATTESTED = ("attested-live", "run_golden", 3)
OBJECTIONS = ("objections", "run_72999f2b0010415b893417c112478095", 1)


def _requirement_assessment(report):
    return next(item for item in report["evidence_assessments"] if item["target_type"] == "requirement")


def _human_result(report):
    assessment = _requirement_assessment(report)
    option = next(item for item in report["comparison"] if item["option_id"] == assessment["option_id"])
    return next(item for item in option["constraint_results"] if item["requirement_id"] == assessment["requirement_id"])


STRUCTURAL = {
    "valuation_date_alone": (ATTESTED, lambda report: report.update(valuation_timezone=None), "Valuation date and timezone must be recorded together"),
    "unknown_timezone": (ATTESTED, lambda report: report.update(valuation_timezone="Mars/Olympus_Mons"), "Valuation requires a valid IANA timezone"),
    "currency_without_valuation_date": (ATTESTED, lambda report: report.update(valuation_date=None, valuation_timezone=None, evidence_valid_through="2026-12-31"),
                                        "Ready decisions require evidence current on the saved valuation date"),
    "issue_twice": (OBJECTIONS, lambda report: report["issues"].append(deepcopy(report["issues"][0])), "Discussion and assessment identities must be unique"),
    "issue_from_an_unlisted_contribution": (OBJECTIONS, lambda report: report["issues"][0].update(source_step_id="step_not_in_this_report"),
                                            "Discussion issue is outside the report contribution/reference scope"),
    "issue_target_outside_the_report": (OBJECTIONS, lambda report: report["issues"][0].update(target_reference_id="evidence_not_in_this_report"),
                                        "Discussion target is outside the report scope"),
    "issue_event_from_an_unlisted_contribution": (OBJECTIONS, lambda report: report["issues"][0]["events"][0].update(step_id="step_not_in_this_report"),
                                                  "Discussion resolution provenance is outside the report scope"),
    "assessment_of_another_run": (ATTESTED, lambda report: _requirement_assessment(report).update(run_id="run_other"),
                                  "Scoped assessment does not match the report run/evidence scope"),
    "assessment_passage_twice": (ATTESTED, lambda report: _requirement_assessment(report).update(reference_ids=_requirement_assessment(report)["reference_ids"] * 2),
                                 "Scoped assessments require unique passage identities"),
    "assessment_of_an_unknown_requirement": (ATTESTED, lambda report: _requirement_assessment(report).update(requirement_id="requirement_not_in_this_report"),
                                             "Scoped assessment target is not valid for this report"),
    "requirement_assessed_twice": (ATTESTED, lambda report: report["evidence_assessments"].append({**_requirement_assessment(report), "id": "assessment_second"}),
                                   "A requirement can publish only one current assessment"),
    "human_verdict_without_its_receipt": (ATTESTED, lambda report: _human_result(report).update(result="fail"),
                                          "A human requirement verdict must retain its owner's exact selected passages and result"),
    "recommendation_relabelled": (ATTESTED, lambda report: report["recommendation"].update(option_label="Another option's label"),
                                  "Recommendation label must match the selected option"),
}


@pytest.mark.parametrize("name", sorted(STRUCTURAL))
def test_each_structural_rule_of_the_report_schema_holds_on_a_read(name):
    """The rules a read still applies to a sealed report (ADR 0012): structure and references, on saved golden reports."""
    (case, run, version), change, message = STRUCTURAL[name]
    report = _golden(case, run, version)
    read, _ = _contexts(report)
    RuntimeDecisionReport.model_validate(report, context=read)
    change(report)
    with pytest.raises(ValueError, match=message):
        RuntimeDecisionReport.model_validate(report, context=read)
