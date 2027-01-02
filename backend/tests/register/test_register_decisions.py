"""Register checks: how the published answer is decided, certified and explained.

Most of these findings are class (b): they close when the Council's acceptance
tests pass on the new path, and these legacy checks are deleted with the code.
Each check runs the real controller, worker and report builder with scripted,
validated live advisers, exactly as the audit's probes did. The two checks on
dated inputs also run a council meeting (prior-audit-recheck-a-1 and -a-7).
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
import json
import re
from uuid import uuid4

from audit_register import assert_corrected, finding
from backend.tests.council import meeting_support as council
import pytest
from register_support import (FAR_DEADLINE, PROVIDERS, api_client, attest_all, attestation_meeting, drain, factory, golden_brief,  # noqa: F401
                              golden_option, inventory_case, labels_case, meeting_brief, option_passages, panel_script, publish_stub, ref_for,
                              run_live, run_simulated, seed, verdict)
from round_robin.api import events
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import ReportVersion, Run, Step
from round_robin.deliberation.scripts import Reading, Script, Truth
from round_robin.orchestration import protocol
from round_robin.orchestration.reporting import comparison_data
from round_robin.providers.base import ProviderFailure
from round_robin.reports import insights
from round_robin.reports.exports import render_saved_report
from round_robin.research import calculator
from round_robin.schemas.briefs import DraftBrief
from sqlalchemy import select


LABELPRO, TAGMASTER = "candidate_a", "candidate_b"


def narrative(report: dict) -> str:
    return " ".join(report.get(key) or "" for key in ("tradeoff", "what_would_change_answer", "next_action"))


@finding("gap-decision-quality-1")
def test_a_wrong_synthesis_is_not_published_over_the_panel_and_the_auditor(factory, monkeypatch):
    """Golden case A1: two proposers and, in one variant, the distinct auditor back LabelPro."""
    published = {}
    for auditor in ("rubber-stamp", "rejects"):
        meeting = run_live(factory, monkeypatch, panel_script(right=LABELPRO, wrong=TAGMASTER, truth={}, auditor=auditor),
                           brief=labels_case(), suffix=f"dq1_{auditor.replace('-', '_')}")
        report = meeting.report
        assert report is not None and report["comparison"], "the meeting published no report"
        published[auditor] = (report.get("recommendation") or {}).get("option_id")
    assert_corrected(published["rejects"] != TAGMASTER,
                     "The synthesizer's wrong pick is published even after the distinct auditor rejected it in both rounds")
    assert_corrected(published["rubber-stamp"] != TAGMASTER,
                     "The synthesizer's wrong pick is published over the two proposers who backed the cheaper option")


@finding("gap-decision-quality-5")
def test_a_cost_dominated_pick_is_never_certified_ready(factory, monkeypatch, tmp_path):
    meeting = run_live(factory, monkeypatch, panel_script(right=LABELPRO, wrong=TAGMASTER, truth={}), brief=labels_case(), suffix="dq5")
    attest_all(factory, tmp_path, meeting.run_id, truth={})
    report = meeting.report
    totals = {row["option_id"]: row["total"] for row in report["comparison"]}
    assert totals[LABELPRO] == "1600.00" and totals[TAGMASTER] == "1840.00"
    certified = (report.get("recommendation") or {}).get("option_id") == TAGMASTER and report["readiness"] == "ready_to_choose"
    assert_corrected(not certified, "A pick that costs USD 240 more than an equally eligible rival is certified ready_to_choose")


@finding("gap-decision-quality-2")
def test_the_decisive_tradeoff_names_the_real_rival(factory, monkeypatch, tmp_path):
    meeting = run_live(factory, monkeypatch, panel_script(right=LABELPRO, wrong=TAGMASTER, truth={}), brief=labels_case(), suffix="dq2")
    attest_all(factory, tmp_path, meeting.run_id, truth={})
    report = meeting.report
    text = narrative(report)
    rival = {TAGMASTER: "LabelPro 300 printer", LABELPRO: "TagMaster subscription"}.get((report.get("recommendation") or {}).get("option_id"))
    assert_corrected(rival is None or rival in text,
                     f"The decisive tradeoff pairs the pick with the status quo and never names the real rival, {rival}")
    assert_corrected(not re.search(r"Keep handwritten labels has the lowest eligible cost", text),
                     "The narrative frames the status quo, which fails the goal, as the lowest eligible cost")


@finding("gap-decision-quality-3")
def test_an_owner_attested_pass_beats_a_model_fail(factory, monkeypatch, tmp_path):
    """Golden case C3: both apps handle two shops; the wrong synthesizer claims Shopline fails."""
    requirement = "requirement_multisite"
    truth = {(LABELPRO, requirement): "pass", (TAGMASTER, requirement): "pass"}
    brief = inventory_case((requirement, "Must support inventory across two shop locations"), "Track stock across our two shops.",
                           ["Both apps were tested with our two shops and handled both locations."])
    script = panel_script(right=LABELPRO, wrong=TAGMASTER, truth=truth, wrong_claims={(LABELPRO, requirement): "fail"})
    meeting = run_live(factory, monkeypatch, script, brief=brief, suffix="dq3")
    recorded = attest_all(factory, tmp_path, meeting.run_id, truth=truth)
    assert (LABELPRO, "requirement", requirement, "pass") in recorded
    report = meeting.report
    certified = (report.get("recommendation") or {}).get("option_id") == TAGMASTER and report["readiness"] == "ready_to_choose"
    assert_corrected(not certified, "The dearer rival is certified ready_to_choose although the owner attested that the cheaper option passes")
    assert_corrected(not re.search(r"Does Shopline inventory app meet the hard requirement", report.get("next_action") or ""),
                     "The next action re-asks the question the owner just answered")


@finding("calculation-readiness-3")
def test_an_owner_attested_fail_removes_the_recommendation(factory, monkeypatch, tmp_path):
    """Golden case C1: the owner knows Shopline cannot connect to Square; the models claim it passes."""
    requirement = "requirement_square"
    truth = {(LABELPRO, requirement): "fail", (TAGMASTER, requirement): "pass"}
    brief = inventory_case((requirement, "Must integrate with our Square point-of-sale system"), "Track stock automatically from Square sales.",
                           ["In our demo, Shopline could not connect to Square."])
    script = panel_script(right=TAGMASTER, wrong=LABELPRO, truth=truth, wrong_claims={(LABELPRO, requirement): "pass"})
    meeting = run_live(factory, monkeypatch, script, brief=brief, suffix="cr3")
    recorded = attest_all(factory, tmp_path, meeting.run_id, truth=truth)
    assert (LABELPRO, "requirement", requirement, "fail") in recorded
    report = meeting.report
    assert_corrected((report.get("recommendation") or {}).get("option_id") != LABELPRO,
                     "The owner's 'fail' attestation is published as unknown/disputed and the failing option stays recommended")


@finding("tests-slice-1-6")
def test_an_offers_attestation_offers_and_accepts_only_its_own_and_neutral_passages(factory, tmp_path):
    """The kit probes probe_requirement_attestation_scope.py and probe_f6_foreign_only_attestation.py on a completed
    simulated meeting whose quote lines each cite their own source, with an uploaded site survey tied to no offer, and
    Option B's quote valid for three more days. A requirement of Option A offers and accepts Option A's passages and the
    survey, never Option B's or the status quo's: a client that sends the whole offered list, or one that cites only
    Option B's quote, cannot make another offer's quote the basis of Option A's verdict, its receipt or its exports, and
    Option A's attestation does not lapse with Option B's quote."""
    from round_robin.api.assessments import _evidence
    from round_robin.research.discussion import current_assessments

    today = datetime.now(timezone.utc).date()
    meeting = attestation_meeting(factory, suffix="ts16", valid_until={"option_b": (today + timedelta(days=3)).isoformat()})
    own, neutral = option_passages(factory, meeting.run_id)
    assert meeting.run.status == "completed" and all(own.values()) and len(neutral) == 1
    labels = {option["id"]: option["label"] for option in meeting.run.configuration["resolved_brief"]["options"]}

    def foreign(option_id, references):
        return sorted(set(references) - own[option_id] - neutral)

    path = f"/api/runs/{meeting.run_id}"
    with api_client(factory, tmp_path) as client:
        page = client.get(path + "/assessments").json()
        requirements = [target for target in page["targets"] if target["target_type"] == "requirement"]
        assert requirements
        for target in requirements:
            offered, option_id = target["reference_ids"], target["option_id"]
            assert_corrected(not foreign(option_id, offered),
                             f"The requirement target '{target['label']}' offers {len(offered)} passages, {len(foreign(option_id, offered))} of "
                             f"them other offers' quote passages: {foreign(option_id, offered)}")
            assert_corrected(set(offered) == own[option_id] | neutral,
                             f"The requirement target '{target['label']}' does not offer exactly {labels[option_id]}'s own passages and the "
                             f"passage tied to no offer: {sorted(offered)}")
        target = next(item for item in requirements if item["option_id"] == "option_a")
        body = {"command_id": str(uuid4()), "expected_run_version": page["run_version"], "target_type": "requirement", "option_id": "option_a",
                "requirement_id": target["requirement_id"], "target_hash": target["target_hash"], "result": "pass", "valid_until": None,
                "attestation": "I attest the exact supplied inputs and referenced evidence for this comparison."}
        rival_only = client.post(path + "/assessments", json={**body, "reference_ids": [sorted(own["option_b"])[0]]})
        assert_corrected((rival_only.status_code, rival_only.json().get("error", {}).get("code")) == (422, "attestation_reference_out_of_scope"),
                         f"An attestation that Option A meets '{target['label']}' citing only Option B's quote passage is answered "
                         f"{rival_only.status_code}: {rival_only.text[:300]}")
        # The probe's replay of the slice tests' payload() helper: a client that sends the target's whole offered list.
        page = client.get(path + "/assessments").json()
        target = next(item for item in page["targets"] if item["target_type"] == "requirement" and item["option_id"] == "option_a"
                      and item["requirement_id"] == body["requirement_id"])
        recorded = client.post(path + "/assessments", json={**body, "command_id": str(uuid4()), "expected_run_version": page["run_version"],
                                                            "reference_ids": target["reference_ids"]})
        assert recorded.status_code == 201, recorded.text
        receipt = recorded.json()["current_items"][-1]
        assert_corrected(not foreign("option_a", receipt["reference_ids"]),
                         f"The saved receipt for Option A cites other offers' quote passages: {foreign('option_a', receipt['reference_ids'])}")
        report = client.get(path + "/report").json()
        verdict = next(item for item in next(row for row in report["comparison"] if row["option_id"] == "option_a")["constraint_results"]
                       if item["requirement_id"] == target["requirement_id"])
        assert verdict["method"] == "human" and verdict["result"] == "pass", verdict
        assert_corrected(not foreign("option_a", verdict["basis_refs"]),
                         f"The report's verdict that Option A passes rests on other offers' quote passages: {foreign('option_a', verdict['basis_refs'])}")
        sources = client.get(path + "/snapshot").json()["evidence"]
    markdown = render_saved_report(report, "markdown", title="Choose a workshop label system", sources=sources)[0].decode().replace("\\", "")
    cited = markdown.split("Cited passages", 1)[1].split("Exact supplied inputs attested", 1)[0]
    assert_corrected(not [reference for reference in own["option_b"] | own["option_status_quo"] if reference in cited],
                     "The Markdown export lists another offer's quote passage among the passages cited for Option A")
    with factory() as session:
        run = session.get(Run, meeting.run_id)
        evidence = _evidence(session, run)
        later = current_assessments(run, evidence, now=datetime.now(timezone.utc) + timedelta(days=5))
    assert_corrected([(item["option_id"], item["requirement_id"]) for item in later] == [("option_a", target["requirement_id"])],
                     "Option A's requirement attestation lapses once Option B's quote expires, because it cites Option B's passages")


# --- the panel, the chair and the correction loop ------------------------------

def normalized(report: dict) -> str:
    """The report as an owner or export sees it, with run-specific identifiers and times erased."""
    text = json.dumps({key: value for key, value in report.items() if key not in {"id", "run_id"}}, sort_keys=True)
    text = re.sub(r"\b(run|meeting|report|step|event|claim|issue|objection|assessment|preflight|evidence|calc|outcome)_[A-Za-z0-9]+", r"\1_*", text)
    return re.sub(r"\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})?", "<time>", text)


OPTION_A = re.compile(r"option[ _]a\b", re.IGNORECASE)
OPTION_B = re.compile(r"option[ _]b\b", re.IGNORECASE)
CONTESTED = re.compile(r"\bcontested\b|overrul|\bsplit\b|disagree", re.IGNORECASE)


def leaves(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, (*path, index))
    else:
        yield path, value


def shows_the_panels_pick(overruled: dict, agreed: dict) -> bool:
    """True when a field of the overruled report records the panel's own pick or flags the split.

    Either a value names Option A where the agreeing panel's report names Option B
    (or has no such field), or a value marks the result contested or overruled.
    Differences elsewhere, such as an unrelated new field, do not count.
    """
    mine, theirs = dict(leaves(json.loads(normalized(overruled)))), dict(leaves(json.loads(normalized(agreed))))
    for path, value in mine.items():
        other = theirs.get(path)
        if value == other:
            continue
        if OPTION_A.search(str(value)) and (other is None or OPTION_B.search(str(other))):
            return True
        if CONTESTED.search(str(value)) and not (other is not None and CONTESTED.search(str(other))):
            return True
    return False


def overruling_script(proposal_pick: str):
    """Probe 02/X: the three proposals pick proposal_pick; the synthesizer and auditor settle on option_b."""
    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a, b = ref_for(request, "option_a"), ref_for(request, "option_b")
        reference = {"option_a": a, "option_b": b}
        if request.stage == "proposal":
            return {"summary": f"{proposal_pick} is preferred under the 12-month horizon.", "recommendation_option_id": proposal_pick,
                    "reference_ids": [reference[proposal_pick]],
                    "constraints": [verdict(proposal_pick, "requirement_goal", "pass", reference[proposal_pick])]}
        goal = [verdict("option_b", "requirement_goal", "pass", b)]
        if request.stage == "synthesis":
            return {"summary": "Choose Option B: its lower recurring cost is the better long-run fit.",
                    "recommendation_option_id": "option_b", "reference_ids": [b], "constraints": goal}
        return {"summary": "References resolve; calculations match the packet; no critical defect.",
                "recommendation_option_id": "option_b", "reference_ids": [b], "constraints": goal, "audit_passed": True}
    return script


@finding("deliberation-science-1")
def test_a_unanimous_panel_overruled_by_the_synthesizer_is_visible(factory, monkeypatch):
    overruled = run_live(factory, monkeypatch, overruling_script("option_a"), suffix="ds1_overruled").report
    agreed = run_live(factory, monkeypatch, overruling_script("option_b"), suffix="ds1_agreed").report
    assert overruled is not None and agreed is not None
    assert_corrected(normalized(overruled) != normalized(agreed),
                     "The published report is identical whether the three advisers unanimously agreed or unanimously disagreed with the synthesizer")
    assert_corrected(shows_the_panels_pick(overruled, agreed),
                     "The reports differ, but no field shows that the panel picked Option A or that the synthesizer overruled it")


@finding("deliberation-science-2")
def test_an_unreferenced_audit_defect_cannot_flip_a_unanimous_panel(factory, monkeypatch):
    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a, b = ref_for(request, "option_a"), ref_for(request, "option_b")
        correction = request.stage == "synthesis" and any(peer["stage"] == "audit" for peer in request.peer_outputs)
        if request.stage == "proposal" or (request.stage == "synthesis" and not correction):
            return {"summary": "Option A: lowest comparable cost; meets the workflow need.", "recommendation_option_id": "option_a", "reference_ids": [a]}
        if correction:
            return {"summary": "Corrected per audit: Option B.", "recommendation_option_id": "option_b", "reference_ids": [b],
                    "objection_responses": [{"objection_id": item["id"], "disposition": "answered", "response": "Switched to Option B.", "reference_ids": [b]}
                                            for item in request.open_objections]}
        if n == 1:
            return {"audit_passed": False, "reference_ids": [a], "critical_defects": [f"Option A cannot meet the {FAR_DEADLINE} deadline."]}
        return {"audit_passed": True, "reference_ids": [b],
                "objection_responses": [{"objection_id": item["id"], "disposition": "resolved", "response": "Correction accepted.", "reference_ids": [b]}
                                        for item in request.open_objections]}

    meeting = run_live(factory, monkeypatch, script, suffix="ds2")
    picks = [(step.stage, (step.result_json or {}).get("output", {}).get("recommendation_option_id")) for step in meeting.steps if step.status == "succeeded"]
    assert picks.count(("proposal", "option_a")) == 3
    assert_corrected((meeting.report.get("recommendation") or {}).get("option_id") != "option_b",
                     "One unreferenced free-text audit defect reversed a unanimous panel's pick through the correction round")


@finding("deliberation-science-3")
def test_proposers_receive_assigned_perspectives(factory, monkeypatch):
    meeting = run_live(factory, monkeypatch, lambda provider, request, n: None, suffix="ds3")
    packets = [request.packet() for request in meeting.requests("proposal")]
    assert len(packets) == 3
    roles = [packet.get("role") for packet in packets]
    without_role = {json.dumps({key: value for key, value in packet.items() if key != "role"}, sort_keys=True) for packet in packets}
    assert_corrected(len(without_role) > 1 or not set(roles) <= set(PROVIDERS),
                     f"All three proposers get one identical packet whose only role is the vendor name: {roles}")


@finding("deliberation-science-4")
def test_the_synthesizer_judges_anonymous_peers(factory, monkeypatch):
    """Covers the anonymity half only; the order half is recorded in the entry's notes for the item that fixes it."""
    meeting = run_live(factory, monkeypatch, overruling_script("option_a"), suffix="ds4")
    (synthesis,) = meeting.requests("synthesis")
    peers = synthesis.packet()["peer_outputs"]
    labelled = [peer.get("provider") for peer in peers]
    assert len(peers) == 3
    assert_corrected(not set(labelled) & set(PROVIDERS),
                     f"The synthesizer judges vendor-labelled peers headed by its own proposal: {labelled}")


@finding("deliberation-science-5")
def test_an_agreed_known_unknown_becomes_a_condition_not_a_paid_correction(factory, monkeypatch):
    concern = f"Option A's installation lead time is not stated in the supplied quote, so the {FAR_DEADLINE} deadline cannot be confirmed."

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a = ref_for(request, "option_a")
        update = {"recommendation_option_id": "option_a", "reference_ids": [a]}
        if request.stage == "proposal" and provider == "google":
            update["objections"] = [{"alias": "new_objection_1", "concern": concern, "severity": "material", "option_id": "option_a", "reference_ids": [a]}]
        if request.stage == "synthesis":
            update["objection_responses"] = [{"objection_id": item["id"], "disposition": "answered", "reference_ids": [a],
                                              "response": "No supplied passage states lead time; it remains unknown. The recommendation is conditional on written delivery confirmation."}
                                             for item in request.open_objections]
        if request.stage == "audit":
            update["objection_responses"] = [{"objection_id": item["id"], "disposition": "answered", "reference_ids": [a],
                                              "response": "Agree: lead time is genuinely unknown in the evidence; the condition is correctly stated."}
                                             for item in request.open_objections]
        return update

    meeting = run_live(factory, monkeypatch, script, suffix="ds5")
    syntheses = [step for step in meeting.steps if step.stage == "synthesis"]
    assert_corrected(len(syntheses) == 1, "An agreed known-unknown forced a paid correction round that received no new information")
    assert_corrected(meeting.run.stop_reason != "independent_audit_incomplete_or_negative",
                     "An agreeing audit of a stated condition is reported as independent_audit_incomplete_or_negative")


@finding("calculation-readiness-2")
def test_model_only_infeasibility_needs_a_successful_distinct_audit(factory, monkeypatch):
    def script(provider, request, n):
        if request.stage == "intake":
            return None
        if request.stage == "audit":
            return ProviderFailure("transient", retryable=True, cost_usd=Decimal("0"))
        references = {option["id"]: ref_for(request, option["id"]) for option in request.brief["options"]}
        if request.stage == "proposal":
            return {"recommendation_option_id": "option_a", "reference_ids": [references["option_a"]]}
        return {"recommendation_option_id": None, "reference_ids": sorted(references.values()),
                "constraints": [verdict(option, "requirement_goal", "fail", reference, "Synthesis reading: the cited passage does not establish the replacement workflow.")
                                for option, reference in references.items()]}

    meeting = run_live(factory, monkeypatch, script, suffix="cr2")
    assert not any(step.stage == "audit" and step.status == "succeeded" for step in meeting.steps)
    assert_corrected(meeting.report["readiness"] != "no_feasible_option",
                     "One unaudited synthesis's 'fail' verdicts publish a conclusive 'no feasible option'")


@finding("orchestration-control-3")
def test_a_failed_re_audit_does_not_lend_the_old_verdict_to_the_new_synthesis(factory, monkeypatch):
    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a, b = ref_for(request, "option_a"), ref_for(request, "option_b")
        if request.stage == "proposal":
            return {"recommendation_option_id": "option_a", "reference_ids": [a]}
        if request.stage == "synthesis":
            pick, reference = ("option_a", a) if n == 1 else ("option_b", b)
            return {"recommendation_option_id": pick, "reference_ids": [reference],
                    "objection_responses": [{"objection_id": item["id"], "disposition": "answered", "response": "Reconsidered.", "reference_ids": [reference]}
                                            for item in request.open_objections]}
        if n == 1:
            return {"audit_passed": True, "reference_ids": [a], "critical_defects": ["Option A's recurring cost is understated."]}
        return ProviderFailure("refusal")

    meeting = run_live(factory, monkeypatch, script, suffix="oc3")
    audits = [(step.stage_iteration, step.status) for step in meeting.steps if step.stage == "audit"]
    assert (1, "failed") in audits, audits
    assert_corrected(meeting.report["assessment"]["audit_succeeded"] is False,
                     "The report claims a distinct passing audit for a corrected synthesis that no audit reviewed")


# --- objections ---------------------------------------------------------------

@finding("claims-discussion-3")
def test_an_answer_from_a_superseded_synthesis_cannot_close_an_objection(factory):
    def script(provider, request, n):
        update = {}
        if request.stage == "proposal" and provider == "google":
            update["objections"] = [{"alias": "new_objection_1", "severity": "critical", "option_id": "option_a",
                                     "concern": "Option A's quote may exclude installation; the all-in total could break the budget.",
                                     "reference_ids": [request.evidence[0]["id"]]}]
        if request.stage == "synthesis":
            responses = []
            for item in request.open_objections:
                if n == 1 and item["origin"] == "structured":
                    responses.append({"objection_id": item["id"], "disposition": "answered", "reference_ids": [request.evidence[0]["id"]],
                                      "response": "Installation is included for Option A, so Option A stays within budget."})
                if n == 2 and item["origin"] == "critical_defect":
                    responses.append({"objection_id": item["id"], "disposition": "answered", "reference_ids": [request.evidence[0]["id"]],
                                      "response": "Corrected: the recommendation no longer relies on that installation statement."})
            update["objection_responses"] = responses
        if request.stage == "audit":
            if n == 1:
                update.update(audit_passed=False, critical_defects=["The synthesis relies on an unverified installation statement for Option A."])
            else:
                latest = [peer for peer in request.peer_outputs if peer["stage"] == "synthesis"][-1]["id"]
                update.update(audit_passed=True, critical_defects=[], objection_responses=[
                    {"objection_id": item["id"], "disposition": "resolved", "response": "Accepted.", "reference_ids": [latest]}
                    for item in request.open_objections])
        return update

    meeting = run_simulated(factory, script, suffix="cd3")
    (objection,) = [item for item in meeting.report["issues"] if item["origin"] == "structured"]
    answers = [event for event in objection["events"] if event["disposition"] == "answered"]
    current = max(step.stage_iteration for step in meeting.steps if step.stage == "synthesis")
    answering = {step.id: step.stage_iteration for step in meeting.steps}
    assert current == 1 and answers and all(answering[event["step_id"]] == 0 for event in answers)
    assert_corrected(objection["status"] != "resolved",
                     "A critical objection was closed on an answer from the superseded synthesis")


@finding("claims-discussion-5")
def test_a_decisive_concern_blocks_whichever_field_carries_it(factory):
    concern = "Option B's quote omits the mandatory installation fee; it likely FAILS the budget requirement."

    def arm(field):
        def script(provider, request, n):
            if request.stage not in {"proposal", "audit"}:
                return None
            if field == "dissent":
                return {"dissent": [concern]}
            return {"objections": [{"alias": "new_objection_1", "concern": concern, "severity": "material", "option_id": "option_b"}]}
        return script

    dissent = run_simulated(factory, arm("dissent"), suffix="cd5_dissent").report
    objection = run_simulated(factory, arm("objection"), suffix="cd5_objection").report
    assert objection["readiness_dimensions"]["material_objections_resolved"] is False
    assert_corrected(dissent["readiness_dimensions"]["material_objections_resolved"] is False,
                     "The same unanimous decisive concern stops blocking the decision when a model writes it as dissent")


@finding("tests-slice-2-4")
def test_a_non_responsive_reply_without_the_objector_cannot_resolve_an_objection(factory):
    concern = "Option A's quote excludes site preparation; the all-in cost is understated."
    reply = "Noted; nothing further to add."

    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google":
            return {"objections": [{"alias": "new_objection_1", "concern": concern, "severity": "critical", "option_id": "option_a",
                                    "reference_ids": [request.evidence[0]["id"]]}]}
        if request.stage == "synthesis" and request.open_objections:
            return {"objection_responses": [{"objection_id": item["id"], "disposition": "answered", "response": reply, "reference_ids": []}
                                            for item in request.open_objections]}
        if request.stage == "audit" and request.open_objections:
            synthesis = next(peer["id"] for peer in request.peer_outputs if peer["stage"] == "synthesis")
            return {"objection_responses": [{"objection_id": item["id"], "disposition": "resolved", "response": "ok", "reference_ids": [synthesis]}
                                            for item in request.open_objections]}
        return None

    meeting = run_simulated(factory, script, suffix="ts24")
    (objection,) = [item for item in meeting.report["issues"] if item["origin"] == "structured"]
    objector = meeting.registry["google"].requests
    assert objection["source_provider"] == "google" and objector[0].stage == "proposal"
    # The objector is consulted only if a later request of its own carries the reply to its objection.
    consulted = any(reply in json.dumps(request.packet()) for request in objector[1:])
    assert_corrected(objection["status"] != "resolved" or consulted,
                     "An objection is 'resolved' by a non-responsive reply and an audit 'ok' citing the answer itself, and the objector never sees the reply")


# --- the deterministic core and the report text -----------------------------

def editor_option(option_id: str, label: str, role: str = "candidate", **amounts) -> dict:
    """An option exactly as the live editor seeds it: five blank lines citing one quote."""
    option = golden_option(option_id, label, role=role)
    for component in option["cost_components"]:
        value = amounts.get(component["kind"])
        component["amount"], component["unknown_reason"] = (value, None) if value else (None, "Amount not supplied")
    return option


@finding("calculation-readiness-4")
def test_a_provably_over_budget_option_fails_the_budget_with_open_lines():
    brief = golden_brief("Replace the label printer", "Which offer?", "Pick one",
                         [editor_option("candidate_a", "Amber Supply", upfront="5000"), editor_option("candidate_b", "Cobalt Systems", upfront="5000")],
                         horizon=24, budget="3000").model_dump(mode="json")
    report = publish_stub(brief, chosen="candidate_a", resolve=True)
    rows = {row["option_id"]: row for row in report["comparison"]}
    for option_id in ("candidate_a", "candidate_b"):
        assert rows[option_id]["total"] is None and rows[option_id]["known_subtotal"] == "5000.00"
        budget = {item["requirement_id"]: item for item in rows[option_id]["constraint_results"]}["requirement_budget"]
        assert_corrected(budget["result"] == "fail",
                         f"A known non-negative subtotal of USD 5000 against a USD 3000 budget is reported as an unknown budget result ({option_id})")
        assert_corrected(budget["basis_refs"] == [rows[option_id]["calculation_id"]], f"The budget failure of {option_id} does not cite its calculation")
    assert_corrected((report.get("recommendation") or {}).get("option_id") != "candidate_a",
                     "A provably over-budget option stays the headline recommendation")
    assert_corrected(report["readiness"] == "no_feasible_option",
                     f"Two offers that both provably break the budget are published as {report['readiness']}, not no_feasible_option")
    assert_corrected("simulation cannot establish it" not in json.dumps(report), "A live report says 'simulation cannot establish it'")


QUOTE_DAY = date(2026, 11, 29)


def quote_line(label: str, amount: str, frequency: str, **terms) -> dict:
    """One more line of candidate_a's quote, as an API client sends it."""
    line = {"id": "cost_candidate_a_" + re.sub(r"\W+", "_", label.lower()), "label": label, "kind": "other", "amount": amount,
            "currency": "USD", "quantity": "1", "frequency": frequency, "status": "included", "unknown_reason": None,
            "source_ref": "quote_candidate_a", "unit": "item", "quote_valid_until": None}
    return {**line, **terms}


def quote_row(lines: list, horizon: int, *, upfront: str = "0", **option_terms) -> dict:
    """candidate_a's comparison row: the editor's five standard lines plus ``lines`` and any rate lines."""
    option = golden_option("candidate_a", "Amber Supply", upfront=upfront)
    option["cost_components"] += lines
    option.update(option_terms)
    rows, _ = comparison_data(golden_brief("Quote terms", "Which offer?", "Pick one", [option], horizon=horizon), as_of=QUOTE_DAY)
    return rows[0]


def operations(node):
    """An operation tree's operations, depth first."""
    yield node
    for part in node.operands:
        if hasattr(part, "operands"):
            yield from operations(part)


def valid_brief(option_terms: dict) -> bool:
    option = {**golden_option("candidate_a", "Amber Supply"), **option_terms}
    try:
        golden_brief("Quote terms", "Which offer?", "Pick one", [option])
    except ValueError:
        return False
    return True


def hand_present_value(upfront: str, monthly: str, months: int, annual_percent: str) -> str:
    """An upfront charge in month 1 and a monthly charge in each month, each discounted from the start of its month at
    annual_percent / 12 % a month: exact rational arithmetic, rounded to cents only at the end."""
    factor = 1 / (1 + Fraction(annual_percent) / 1200)
    value = Fraction(upfront) + Fraction(monthly) * sum(factor ** elapsed for elapsed in range(months))
    with localcontext() as context:
        context.prec = 60
        return format((Decimal(value.numerator) / Decimal(value.denominator)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN), "f")


@finding("calculation-readiness-7")
def test_cost_lines_count_by_their_unit_and_express_real_quote_terms(monkeypatch):
    """The kit probe p7_calculator_semantics.py: (1) the unit, (2) quote terms, (3) a foreign line, (4) present value and
    (5) the typed-operation engine, through the report's comparison and a published live report."""
    month_count = quote_row([quote_line("Subscription", "50", "monthly", quantity="12", unit="month")], 12)
    assert_corrected(month_count["total"] != "7200.00",
                     "'$50 per month, quantity 12, unit month' over 12 months totals USD 7200.00: the 12 months are counted twice")
    assert_corrected(month_count["total"] is None and month_count["known_subtotal"] is None
                     and "unit 'month'" in month_count["missing_components"][0],
                     "A per-month line whose quantity counts months again is not refused with a reason that names its unit")
    per_month = quote_row([quote_line("Subscription", "50", "monthly", unit="month")], 12)
    assert_corrected(per_month["total"] == "600.00", "A per-month line in months, one month per monthly charge, does not total USD 600.00 over 12 months")

    evaluated = []
    engine = calculator.evaluate
    monkeypatch.setattr(calculator, "evaluate", lambda operation: evaluated.append(operation) or engine(operation))
    terms = {"an annual charge over 36 months, counted 3 times": (quote_row([quote_line("Maintenance contract", "1200", "annual")], 36), "3600.00"),
             "a quarterly charge over 12 months, counted 4 times": (quote_row([quote_line("Service plan", "150", "quarterly")], 12), "600.00"),
             "a 12-month term inside a 24-month horizon, counted 12 times": (quote_row([quote_line("Subscription", "50", "monthly", term_months=12)], 24), "600.00"),
             "a renewal fee charged in month 13 of a 12-month horizon": (quote_row([quote_line("Renewal fee", "500", "once", start_month=13)], 12), "0.00")}
    for case, (row, expected) in terms.items():
        assert_corrected(row["total"] == expected, f"The calculator cannot express {case}: it totals {row['total']}, not USD {expected}")

    evaluated.clear()
    sales_tax = {"id": "tax_sales", "label": "Sales tax", "percent": "8", "applies_to": ["cost_candidate_a_upfront"],
                 "rate_date": "2026-11-01", "source_ref": "quote_candidate_a"}
    taxed = quote_row([], 12, upfront="1000", tax_rates=[sales_tax])
    assert_corrected(taxed["total"] == "1080.00", f"An 8% sales tax rate line on a USD 1000 line totals {taxed['total']}, not USD 1080.00")
    assert_corrected(bool(evaluated), "The percentage tax is not computed by evaluate(), the typed-operation engine")

    evaluated.clear()
    euro = {"id": "rate_eur_usd", "label": "Reference rate", "from_currency": "EUR", "to_currency": "USD", "rate": "1.08",
            "rate_date": "2026-11-28", "source_ref": "rate_reference"}
    shipping = quote_line("Shipping", "40", "once", currency="EUR")
    converted = quote_row([shipping], 12, upfront="1000", exchange_rates=[euro])
    assert_corrected(converted["total"] == "1043.20", f"A EUR 40 line at a dated 1.08 USD per EUR totals {converted['total']}, not USD 1043.20")
    assert_corrected("convert" in {node.operation for item in evaluated for node in operations(item)},
                     "The conversion does not use evaluate()'s convert operation")
    unconverted = quote_row([shipping], 12, upfront="1000")
    assert_corrected(unconverted["total"] is None and "exchange rate line" in unconverted["missing_components"][0],
                     "A EUR line without a rate line is not refused with a reason that names the missing exchange rate line")
    assert_corrected(not valid_brief({"exchange_rates": [{key: value for key, value in euro.items() if key != "rate_date"}]}),
                     "An exchange rate line without a date is accepted")

    buy = golden_option("option_buy", "Buy", upfront="10000", monthly="50")
    lease = golden_option("option_lease", "Lease", monthly="140")
    brief = golden_brief("Printer", "Buy or lease?", "Print labels", [buy, lease], horizon=120).model_dump(mode="json")
    brief["present_value_rate"] = "6"
    report = publish_stub(brief, chosen="option_buy")
    rows = {row["option_id"]: row for row in report["comparison"]}
    assert_corrected((rows["option_buy"]["total"], rows["option_lease"]["total"]) == ("16000.00", "16800.00"),
                     "The present value replaced the nominal totals")
    expected = {"option_buy": hand_present_value("10000", "50", 120, "6"), "option_lease": hand_present_value("0", "140", 120, "6")}
    assert_corrected({key: row.get("present_value") for key, row in rows.items()} == expected,
                     f"At 120 months and an owner's 6% a year, the rows carry no present value equal to the hand calculation {expected}")
    assert_corrected(report["decision_insights"]["cost_frontier_option_ids"] == ["option_buy"],
                     "The cost ranking no longer uses the nominal totals")
    assert_corrected(any("discounting would change which option costs least" in reason and "Lease" in reason for reason in report["main_reasons"]),
                     "The report does not say that discounting at the owner's rate makes Lease, not Buy, the cheaper option")


ONSITE = "requirement_onsite"


def installer_brief() -> dict:
    """The kit probe p8_live_mode.py's decision: at 12 months the on-site printer totals USD 1600 and the hosted service
    USD 1840 (equal at 20 months), and an on-site installer, a hard requirement, does not apply to the hosted service."""
    return golden_brief("Replace the label printer", "Which label system should we adopt?", "Print shipping labels in-house.",
                        [golden_option("candidate_a", "Amber on-site printer", upfront="1000", monthly="50"),
                         golden_option("candidate_b", "Cobalt hosted labels", upfront="1600", monthly="20")],
                        horizon=12, requirements=[(ONSITE, "An on-site installer is available for set-up")]).model_dump(mode="json")


@finding("calculation-readiness-8")
def test_a_requirement_that_does_not_apply_to_one_offer_leaves_the_cost_ranking_intact(factory, tmp_path):
    """The kit probe p8_live_mode.py, in live and simulated mode. Amber passes the on-site installer requirement, which does
    not apply to Cobalt's hosted service, and the owner attested both. The two offers rank on one cost frontier with the
    dearer one dominated, and the report states that scope instead of a blocker, whichever offer the synthesis picks."""
    brief = installer_brief()
    truth = {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}
    receipts = {("option_costs", option_id, None): "supported" for option_id in ("candidate_a", "candidate_b")}
    receipts.update({("requirement", option_id, requirement_id): result for (option_id, requirement_id), result in truth.items()})
    verdicts = [verdict(option_id, requirement_id, result, f"quote_{option_id}") for (option_id, requirement_id), result in truth.items()]
    reports = {f"live, the synthesis picks {chosen}": publish_stub(brief, chosen=chosen, verdicts=verdicts, attest=receipts)
               for chosen in ("candidate_a", "candidate_b")}
    meeting = run_simulated(factory, brief=DraftBrief.model_validate(brief), suffix="cr8")
    assert attest_all(factory, tmp_path, meeting.run_id, truth)
    reports["simulated, attested through the API"] = meeting.report
    for case, report in reports.items():
        ranking = report["decision_insights"]
        assert_corrected(ranking["cost_comparison_blocker"] is None,
                         f"{case}: a not-applicable result versus a pass blocks the cost ranking ({ranking['cost_comparison_blocker']})")
        assert_corrected((ranking["cost_frontier_option_ids"], ranking["dominated_option_ids"]) == (["candidate_a"], ["candidate_b"]),
                         f"{case}: USD 1600 and USD 1840 are not ranked on one cost frontier with the dearer offer dominated "
                         f"(frontier {ranking['cost_frontier_option_ids']}, dominated {ranking['dominated_option_ids']})")
        reasons = " ".join(report["main_reasons"])
        assert_corrected("common cost ranking is unavailable" not in reasons, f"{case}: the report says that no common cost ranking exists")
        assert_corrected("“An on-site installer is available for set-up” does not apply to Cobalt hosted labels" in reasons,
                         f"{case}: the report does not state that the on-site installer requirement does not apply to Cobalt")
        assert_corrected("USD 240 less" in report["tradeoff"] and "before ranking these options" not in narrative(report),
                         f"{case}: the decisive tradeoff and the next action ask where the requirement applies instead of stating the "
                         f"USD 240 difference: {report['tradeoff']!r} / {report['next_action']!r}")
    assert_corrected(insights.comparable_cost_leaders({ONSITE}, meeting.report["comparison"]) == ["candidate_a"],
                     "The simulated adviser's choice rule (providers/simulated.py) finds no comparable lowest-cost offer between them")


def attested_brief(**changes) -> dict:
    brief = golden_brief("Replace the label printer", "Which printer should we buy?", "Print shipping labels in-house.",
                         [golden_option("candidate_a", "Amber Supply", upfront="1000", monthly="50"),
                          golden_option("candidate_b", "Cobalt Systems", upfront="1600", monthly="20")],
                         horizon=12, requirements=[("requirement_feature", "Prints 4x6 shipping labels")]).model_dump(mode="json")
    brief.update(changes)
    return brief


def attested(brief: dict, **kwargs) -> dict:
    verdicts = [verdict(option["id"], requirement["id"], "pass", f"quote_{option['id']}")
                for option in brief["options"] for requirement in brief["hard_requirements"] if requirement["metric"] == "manual"]
    receipts = {("option_costs", option["id"], None): "supported" for option in brief["options"]}
    receipts.update({("requirement", option["id"], requirement["id"]): "pass" for option in brief["options"]
                     for requirement in brief["hard_requirements"] if requirement["metric"] == "manual"})
    return publish_stub(brief, chosen="candidate_a", verdicts=verdicts, attest=receipts, **kwargs)


def with_deadline(day: str) -> dict:
    """attested_brief with a deadline, and its requirement as the /live editor writes it (setDeadline)."""
    brief = attested_brief(deadline=day)
    brief["hard_requirements"].append({"id": "requirement_deadline", "description": f"Complete by {day}; obtain a committed supplier schedule",
                                       "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None})
    return brief


def phoenix_noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 19, 0, tzinfo=timezone.utc)


def exported(report: dict) -> str:
    return render_saved_report(report, "markdown", title="Replace the label printer", sources=[])[0].decode().replace("\\", "")


@pytest.fixture
def council_app(tmp_path):
    made = council.application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def council_decision(app, brief: dict, day: date, readings: tuple = ()) -> tuple[str, dict]:
    """A council meeting on ``brief``, first admitted on ``day``, whose three advisers rank Amber (O1) first and hold
    ``readings``, run by the real worker: its run's ID and the decision its published report holds."""
    factory, script = app.state.session_factory, Script("oracle", Truth(("O1",), readings))
    run_id = council.seed(factory, council.council_run_configuration(), payload=brief, suffix=uuid4().hex, day=day)
    council.drain(factory, council.registry({letter: script for letter in "ABC"}))
    with factory() as session:
        return run_id, session.scalar(select(ReportVersion.content).where(ReportVersion.run_id == run_id))["decision"]


def a_ready_council_decision_expires_and_its_deadline_is_checked(app, monkeypatch) -> None:
    """prior-audit-recheck-a-1 on the council path. The deadline is a must-have that no council route lets the owner attest
    yet, so that decision is conditional on each of the three days, and only the day after names a passed deadline."""
    start = date(2026, 11, 29)
    run_id, ready = council_decision(app, attested_brief(hard_requirements=[]), start)
    assert (ready["recommended"], ready["readiness"]) == ("O1", "ready_to_choose")
    assert_corrected(ready["decision_valid_through"] == "2026-12-29", f"A ready decision on undated quotes does not hold for 30 days: {ready['decision_valid_through']}")
    for days, shown in ((30, "ready_to_choose"), (31, None)):
        monkeypatch.setattr(events, "utcnow", lambda days=days: phoenix_noon(start + timedelta(days=days)))
        with app.state.session_factory() as session:
            readiness = events.run_view(session, session.get(Run, run_id))["readiness"]
        assert_corrected(readiness == shown, f"{days} days after the quotes were entered the run shows readiness {readiness}, not {shown}")
    deadline = date(2026, 12, 10)
    for offset in (-1, 0, 1):
        _, decision = council_decision(app, with_deadline(deadline.isoformat()), deadline + timedelta(days=offset))
        assert (decision["recommended"], decision["readiness"]) == ("O1", "conditional")
        passed = [text for text in decision["conditions"] if text.startswith("Deadline passed: the decision deadline, 2026-12-10,")]
        assert_corrected(passed == (decision["conditions"][:1] if offset > 0 else []) and bool(passed) == (offset > 0),
                         f"Valued {offset} days from its deadline, the decision's conditions are {decision['conditions']}")


@finding("prior-audit-recheck-a-1")
@pytest.mark.parametrize("path", ["legacy", "council"])
def test_a_ready_report_expires_and_the_deadline_is_checked(path, council_app, monkeypatch):
    """The kit probes probe_f1_expiry.py (cases B and E) and probe_e2e_api_test.py: two quotes typed into the /live editor,
    which dated no quote, and an owner who attested every cost and requirement on 2026-11-29. A ready report says how long
    it holds; rebuilt a year later, or once the 30-day freshness window of its undated quotes has passed, it is conditional
    and names the stale quotes; and a deadline gives ready, ready and conditional ('Deadline passed') on the day before it,
    on it and on the day after it, in the report and in its export."""
    if path == "council":
        a_ready_council_decision_expires_and_its_deadline_is_checked(council_app, monkeypatch)
        return
    start = phoenix_noon(date(2026, 11, 29))
    first = attested(attested_brief(), created_at=start, published_at=start)
    assert first["readiness"] == "ready_to_choose"
    year_later = attested(attested_brief(), created_at=start, published_at=start + timedelta(days=365))
    assert_corrected(year_later["readiness"] != "ready_to_choose", "A ready_to_choose report on undated quotes never expires: it republishes 'ready' a year later")
    past = attested(with_deadline("2026-11-20"), created_at=start, published_at=start)
    assert_corrected(past["readiness"] != "ready_to_choose", "The brief's deadline had passed at publication, yet the report says ready_to_choose")

    def stale_quote_named(report, day):
        return any(f"{label}: the quote for" in reason and "30-day freshness window" in reason and f"its window started on {day}" in reason
                   for label in ("Amber Supply", "Cobalt Systems") for reason in report["readiness_reasons"])

    assert_corrected(first["evidence_valid_through"] == "2026-12-29",
                     f"A ready report on undated quotes states no end to its validity ({first['evidence_valid_through']}), not its 30-day window")
    for days, ready in ((30, True), (31, False), (365, False)):
        rebuilt = attested(attested_brief(), created_at=start, published_at=start + timedelta(days=days))
        assert_corrected(rebuilt["readiness"] == ("ready_to_choose" if ready else "conditional")
                         and (rebuilt.get("recommendation") or {}).get("option_id") == "candidate_a",
                         f"Rebuilt {days} days after the quotes were entered, the report is {rebuilt['readiness']}, not "
                         f"{'ready' if ready else 'conditional with its recommendation'}")
        assert_corrected(ready or stale_quote_named(rebuilt, "2026-11-29"),
                         f"Rebuilt {days} days later, no reason names the undated quotes and their freshness window: {rebuilt['readiness_reasons']}")
    deadline = date(2026, 12, 10)
    for offset, readiness in ((-1, "ready_to_choose"), (0, "ready_to_choose"), (1, "conditional")):
        valuation = deadline + timedelta(days=offset)
        report = attested(with_deadline(deadline.isoformat()), created_at=start, published_at=phoenix_noon(valuation))
        passed = [reason for reason in report["readiness_reasons"] if reason.startswith("Deadline passed: the decision deadline, 2026-12-10,")]
        assert_corrected((report["readiness"], bool(passed)) == (readiness, offset > 0),
                         f"With the deadline {deadline} and the valuation date {valuation}, the report is {report['readiness']} "
                         f"(deadline passed named: {bool(passed)})")
        markdown = exported(report)
        assert_corrected(("Deadline passed: the decision deadline, 2026-12-10" in markdown) == (offset > 0),
                         f"The export of the report valued on {valuation} does not state whether the deadline {deadline} has passed")
        assert_corrected(offset > 0 or (report["evidence_valid_through"] == "2026-12-10" and "Valid through: 2026-12-10." in markdown),
                         f"A ready report valued on {valuation} does not hold only through its deadline ({report['evidence_valid_through']})")
    assert_corrected(any(reason.startswith("Deadline passed: the decision deadline, 2026-11-20, is before this valuation date, 2026-11-29.")
                         for reason in past["readiness_reasons"]),
                     f"The report published after its deadline does not say the deadline passed: {past['readiness_reasons']}")


FOUR_INCH = "requirement_labels"


def labels_brief(*, cobalt=("1600", "20"), budget: str | None = None) -> dict:
    """The kit probes' decision (probe_f1_overreach.py, probe_a7_live.py): at 12 months Amber totals USD 1600; Cobalt totals
    USD 1840 unless ``cobalt`` sets its upfront and monthly amounts; both must print 4-inch labels, and with ``budget`` cost
    at most that."""
    return golden_brief("Replace the label printer", "Which printer should we buy?", "Print shipping labels in-house.",
                        [golden_option("candidate_a", "Amber", upfront="1000", monthly="50"),
                         golden_option("candidate_b", "Cobalt", upfront=cobalt[0], monthly=cobalt[1])],
                        horizon=12, budget=budget, requirements=[(FOUR_INCH, "Prints 4-inch labels")]).model_dump(mode="json")


def date_lines(brief: dict, option_id: str, *, kinds=None, status: str | None = None, until: str = "2026-11-01") -> dict:
    for line in next(option for option in brief["options"] if option["id"] == option_id)["cost_components"]:
        if kinds is None or line["kind"] in kinds:
            line["quote_valid_until"] = until
            if status:
                line["status"] = status
    return brief


def open_rebate(brief: dict, option_id: str) -> dict:
    """Add to the option a loyalty rebate whose amount is not quoted yet: its total is then incomplete, but no higher than
    its current lines' total."""
    option = next(option for option in brief["options"] if option["id"] == option_id)
    option["cost_components"].append({**option["cost_components"][0], "id": f"cost_{option_id}_rebate", "label": "Loyalty rebate",
                                      "kind": "discount", "amount": None, "unknown_reason": "Not quoted yet"})
    return brief


def spec_report(brief: dict, *, cobalt: str = "fail") -> dict:
    """Amber passes on its spec sheet and the owner attested it and both quotes; Cobalt's spec sheet gives ``cobalt``.
    The synthesis and the audit recommend Amber. Published on 2026-11-29."""
    verdicts = [verdict("candidate_a", FOUR_INCH, "pass", "spec_amber", "The spec sheet lists 4-inch labels."),
                verdict("candidate_b", FOUR_INCH, cobalt, "spec_cobalt", "The spec sheet states the label width.")]
    receipts = {("option_costs", "candidate_a", None): "supported", ("option_costs", "candidate_b", None): "supported",
                ("requirement", "candidate_a", FOUR_INCH): "pass"}
    return publish_stub(brief, chosen="candidate_a", verdicts=verdicts, attest=receipts, extra_evidence=("spec_amber", "spec_cobalt"))


def an_expired_quote_conditions_a_council_decision_only_where_it_can_change_it(app) -> None:
    """prior-audit-recheck-a-7 on the council path, where dates change the readiness and never the vote."""
    def dated(option_id: str) -> dict:
        brief = date_lines(labels_brief(), option_id)
        brief["user_facts"] = ["The spec sheets show that Amber prints 4-inch labels and that Cobalt prints 2-inch labels only."]
        facts = council.frame_and_pack(brief, date(2026, 11, 29))[1].items
        sheet = next(item.handle for item in facts if item.text.startswith("The spec sheets"))
        return council_decision(app, brief, date(2026, 11, 29), (Reading("O1", "K1", "pass", (sheet,)), Reading("O2", "K1", "fail", (sheet,), True)))[1]

    def expiry(decision: dict, label: str) -> str | None:
        return next((text for text in decision["reasons"] if text.startswith(f"{label}: the quote for") and "expired on 2026-11-01" in text), None)

    excluded = dated("candidate_b")
    assert [(item["option"], item["rule"]) for item in excluded["eliminated"]] == [("O2", "1c")]
    named = expiry(excluded, "Cobalt")
    assert_corrected(excluded["recommended"] == "O1" and named is not None and excluded["reasons"][-1] == named and named not in excluded["conditions"],
                     f"Cobalt's expired quote, which fails a must-have, costs Amber its place or is not named last as a note: {excluded['reasons']}")
    chosen = dated("candidate_a")
    assert_corrected((chosen["recommended"], chosen["readiness"]) == ("O1", "conditional") and expiry(chosen, "Amber") == chosen["reasons"][0] == chosen["conditions"][0],
                     f"Amber's own expired quote is not the first condition on it: {chosen['reasons']}")


@finding("prior-audit-recheck-a-7")
@pytest.mark.parametrize("path", ["legacy", "council"])
def test_an_expired_quote_withdraws_a_recommendation_only_where_it_can_change_it(path, council_app):
    """The kit probes probe_f1_overreach.py, probe_f1_expiry.py (case D) and probe_a7_live.py, on 2026-11-29. An expired
    quote on a rival that a documented hard-requirement failure already excludes, or on a rival that even at its lowest
    possible total cannot undercut the recommendation, keeps 'recommend Amber' and names the expiry; an expired date on a
    not-applicable line changes nothing; and an expiry on Amber itself, or on a rival that a current quote could still make
    cheaper, withdraws the recommendation with a reason that names the quote and its date. When Amber's own total is
    incomplete, Cobalt's expiry withdraws it unless even Cobalt's lowest possible total is not below Amber's highest possible
    total (an open rebate leaves that at USD 1600). An expiry that cannot change the recommendation is named after every other
    reason, so it never stands as the report's largest uncertainty; and when Amber already fails a hard requirement (a USD 1500
    budget), no expiry reason speaks of a recommendation of Amber or asks the owner to renew a quote to restore it."""
    if path == "council":
        an_expired_quote_conditions_a_council_decision_only_where_it_can_change_it(council_app)
        return

    def recommended(report):
        return (report.get("recommendation") or {}).get("option_label")

    def decided(report):
        # Every field but the owner receipts' target hashes, which bind the exact inputs, the dated line among them.
        return {**report, "evidence_assessments": [{key: value for key, value in item.items() if key != "target_hash"}
                                                   for item in report["evidence_assessments"]]}

    def named(report, label, *words):
        return next((reason for reason in report["readiness_reasons"] if reason.startswith(f"{label}: the quote for")
                     and "expired on 2026-11-01" in reason and all(word in reason for word in words)), None)

    excluded = spec_report(date_lines(labels_brief(), "candidate_b"))
    assert excluded["comparison"][1]["constraint_results"][0]["result"] == "fail"
    assert_corrected(recommended(excluded) == "Amber",
                     f"An expired quote on Cobalt, which already fails a documented hard requirement, removes the recommendation of Amber "
                     f"({excluded['readiness']}: {excluded['readiness_reasons']})")
    assert_corrected(named(excluded, "Cobalt", "does not change the recommendation of Amber", "already fails a hard requirement"),
                     f"No reason names Cobalt's expired quote and its date: {excluded['readiness_reasons']}")
    for option_id in ("candidate_b", "candidate_a"):
        plain = spec_report(date_lines(labels_brief(), option_id, kinds={"maintenance"}, status="not_applicable", until=None))
        dated = spec_report(date_lines(labels_brief(), option_id, kinds={"maintenance"}, status="not_applicable"))
        assert plain["readiness"] == "ready_to_choose" and recommended(plain) == "Amber"
        assert_corrected(decided(dated) == decided(plain), f"An expired date on {option_id}'s not-applicable maintenance line changes the report "
                                         f"({dated['readiness']}, recommendation {recommended(dated)})")
    chosen = spec_report(date_lines(labels_brief(), "candidate_a"))
    assert_corrected(recommended(chosen) is None and chosen["readiness"] == "insufficient_evidence"
                     and named(chosen, "Amber", "the recommendation of Amber is withdrawn") == chosen["readiness_reasons"][0],
                     f"An expired quote on Amber itself does not withdraw the recommendation with a reason naming it: {chosen['readiness_reasons']}")
    cheaper = spec_report(date_lines(labels_brief(cobalt=("1400", "40")), "candidate_b", kinds={"recurring"}), cobalt="pass")
    assert_corrected(recommended(cheaper) is None and named(cheaper, "Cobalt", "could still make Cobalt cheaper than Amber",
                                                           "USD 1400.00", "USD 1600.00") == cheaper["readiness_reasons"][0],
                     f"Cobalt's expired monthly price, without which Cobalt could cost USD 1400, does not withdraw Amber with a reason "
                     f"naming it: {cheaper['readiness_reasons']}")
    dominated = spec_report(date_lines(labels_brief(cobalt=("1700", "20")), "candidate_b", kinds={"recurring"}), cobalt="pass")
    assert_corrected(recommended(dominated) == "Amber" and named(dominated, "Cobalt", "cannot undercut the recommendation of Amber",
                                                                 "USD 1700.00", "USD 1600.00"),
                     f"An expired monthly price on Cobalt, which costs at least USD 1700 whatever it renews at, removes the recommendation "
                     f"of the USD 1600 Amber or never names the expiry ({dominated['readiness']}: {dominated['readiness_reasons']})")
    # Amber's own total incomplete: with its maintenance amount unknown it has no upper limit, so the same expiry on Cobalt
    # could still undercut it; with only a rebate open it is at most USD 1600, so Cobalt still cannot.
    unknown_maintenance = labels_brief(cobalt=("1700", "20"))
    next(line for line in unknown_maintenance["options"][0]["cost_components"] if line["kind"] == "maintenance").update(
        amount=None, unknown_reason="Not quoted")
    unbounded = spec_report(date_lines(unknown_maintenance, "candidate_b", kinds={"recurring"}), cobalt="pass")
    bounded = spec_report(date_lines(open_rebate(labels_brief(cobalt=("1700", "20")), "candidate_a"), "candidate_b", kinds={"recurring"}),
                          cobalt="pass")
    assert unbounded["comparison"][0]["total"] is None and bounded["comparison"][0]["total"] is None
    assert_corrected(recommended(unbounded) is None and named(unbounded, "Cobalt", "(Amber's own total has no upper limit)",
                                                             "the recommendation of Amber is withdrawn") == unbounded["readiness_reasons"][0],
                     f"With Amber's maintenance amount unknown, so that its own total has no upper limit, Cobalt's expired monthly price, "
                     f"which a current quote could still make cheaper, does not withdraw Amber with a reason naming it: "
                     f"{unbounded['readiness_reasons']}")
    assert_corrected(recommended(bounded) == "Amber" and named(bounded, "Cobalt", "cannot undercut the recommendation of Amber", "USD 1700.00",
                                                               "USD 1600.00") == bounded["readiness_reasons"][-1],
                     f"With only a rebate open on Amber, whose total can then be no higher than USD 1600, an expired monthly price on Cobalt, "
                     f"which costs at least USD 1700, removes the recommendation of Amber or is not named last "
                     f"({bounded['readiness']}: {bounded['readiness_reasons']})")
    for report, words in ((excluded, "does not change the recommendation of Amber"), (dominated, "cannot undercut the recommendation of Amber")):
        note = named(report, "Cobalt", words)
        assert_corrected(report["readiness_reasons"][-1] == note and report["largest_uncertainty"] != note,
                         f"Cobalt's expired quote, which cannot change the recommendation, is not named last or leads the report: "
                         f"{report['readiness_reasons']}")
    # Amber's USD 1600 fails a USD 1500 budget, so the hard-requirement veto has already removed the pick: Cobalt under the
    # budget (S1), both over it (S2), or only Amber's own maintenance quote expired (S3).
    outcomes = {"insufficient_evidence": "No defensible preferred option with a feasibility basis has been established.",
                "no_feasible_option": "Every considered option fails a hard requirement within its stated evidence or supplied-input scope; this is "
                                      "not independent supplier certification."}
    for cobalt, option_id, kinds, label, line, readiness in ((("1000", "20"), "candidate_b", {"recurring"}, "Cobalt", "Monthly recurring cost", "insufficient_evidence"),
                                                             (("1600", "20"), "candidate_b", {"recurring"}, "Cobalt", "Monthly recurring cost", "no_feasible_option"),
                                                             (("1000", "20"), "candidate_a", {"maintenance"}, "Amber", "Monthly maintenance cost", "insufficient_evidence")):
        vetoed = spec_report(date_lines(labels_brief(cobalt=cobalt, budget="1500"), option_id, kinds=kinds), cobalt="pass")
        assert (recommended(vetoed), vetoed["readiness"]) == (None, readiness)
        expiry = f"{label}: the quote for {line} expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown."
        assert_corrected(vetoed["readiness_reasons"] == [outcomes[readiness], expiry],
                         f"With Amber over the budget, {label}'s expired quote is described as changing a recommendation the report does not make, "
                         f"or leads the report: {vetoed['readiness_reasons']}")


def three_suppliers(*, cobalt_installation: bool) -> dict:
    cobalt = golden_option("opt_b", "Cobalt", upfront="1600", monthly="20")
    if not cobalt_installation:
        cobalt["cost_components"] = [item for item in cobalt["cost_components"] if item["kind"] != "installation"]
    brief = golden_brief("Label printer service", "Which supplier should we use?", "Keep labels printing.",
                         [golden_option("opt_a", "Amber", upfront="1000", monthly="50"), cobalt, golden_option("opt_c", "Copper", upfront="1700", monthly="20")],
                         horizon=12, requirements=[("req_support", "Vendor provides on-site support")]).model_dump(mode="json")
    brief["preferences"] = [{"id": "pref_repair", "description": "Prefer same-day on-site repair", "rank": 1, "origin": "user_supplied"}]
    return brief


def supported(brief: dict) -> list:
    return [verdict(option["id"], "req_support", "pass", f"quote_{option['id']}", "The quote states on-site support.") for option in brief["options"]]


@finding("decision-report-builders-1")
def test_an_incomplete_recommended_option_stays_in_the_narrative():
    brief = three_suppliers(cobalt_installation=False)
    report = publish_stub(brief, chosen="opt_b", verdicts=supported(brief))
    labels = {option["id"]: option["label"] for option in brief["options"]}
    chosen = (report.get("recommendation") or {}).get("option_id")
    assert_corrected(chosen is None or labels[chosen] in narrative(report),
                     "The recommended option vanishes from the tradeoff, what-would-change and next-action text, which compare two other options")


@finding("decision-report-builders-2")
def test_what_would_change_a_non_cost_choice_is_stated():
    brief = three_suppliers(cobalt_installation=True)
    brief["options"] = [brief["options"][0], brief["options"][1]]
    report = publish_stub(brief, chosen="opt_b", verdicts=supported(brief))
    change = report["what_would_change_answer"] or ""
    assert report["recommendation"]["option_id"] == "opt_b"
    assert_corrected(not re.search(r"would have to close a USD [0-9.,]+ gap", change),
                     f"'What would change the answer?' tells the owner to close a cost gap that changes nothing: {change!r}")
    assert_corrected(re.search(r"(?i)break-even|month 20|20 months", change),
                     "'What would change the answer?' hides the month-20 break-even")


@finding("e2e-dynamic-run-2")
def test_a_free_status_quo_that_fails_the_goal_is_not_the_headline(factory):
    report = run_simulated(factory, brief=labels_case(), suffix="e2e2").report
    assert report["simulated"] is True
    assert_corrected((report.get("recommendation") or {}).get("option_id") != "status_quo",
                     "The USD 0 status quo, which the brief says fails the goal, wins by the lowest-cost rule")


@finding("prompt-context-engineering-5")
def test_a_model_verdict_is_checked_against_the_cited_passage(factory, monkeypatch):
    brief = meeting_brief().model_dump(mode="json")
    brief["hard_requirements"].append({"id": "requirement_install_date", "description": "The installer guarantees completion before 15 December 2026.",
                                       "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None})

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        b = ref_for(request, "option_b")
        return {"recommendation_option_id": "option_b", "reference_ids": [b], "constraints": [verdict(
            "option_b", "requirement_install_date", "pass", b, "The installer contractually guarantees completion before 15 December 2026.")]}

    meeting = run_live(factory, monkeypatch, script, brief=DraftBrief.model_validate(brief), suffix="pce5")
    row = next(row for row in meeting.report["comparison"] if row["option_id"] == "option_b")
    result = next(item for item in row["constraint_results"] if item["requirement_id"] == "requirement_install_date")
    cited = {item["id"]: item for item in meeting.requests("synthesis")[0].evidence}[result["basis_refs"][0]] if result["basis_refs"] else None
    assert cited is not None and "December" not in json.dumps(cited)
    assert_corrected(result["result"] != "pass",
                     "A fabricated 'pass' citing a cost passage that says nothing about the requirement replaces 'unknown'")


@finding("docs-product-plans-3")
def test_a_general_non_purchase_question_gets_a_meeting(factory):
    question = "Should our 6-person design agency move to a four-day work week next quarter?"
    alone = run_simulated(factory, brief=DraftBrief(revision=1, title="Four-day week?", question=question,
                                                    goal="Decide on our working pattern for next quarter.", currency="USD"), suffix="dpp3_alone")
    two = DraftBrief(revision=1, title="Four-day week?", question=question, goal="Keep client delivery on time while improving retention.",
                     currency="USD", horizon_months=12,
                     options=[{"id": "opt_4day", "label": "Four-day week", "provenance": "user_supplied"},
                              {"id": "opt_5day", "label": "Keep five-day week", "provenance": "user_supplied", "role": "candidate"}],
                     hard_requirements=[{"id": "req_sla", "description": "Client response time stays under one business day.",
                                         "origin": "user_supplied", "metric": "manual", "operator": "manual"}])
    framed = run_simulated(factory, brief=two, suffix="dpp3_two").report
    assert_corrected(not re.search(r"(?i)installation|tax and delivery|maintenance", framed["next_action"] or ""),
                     f"A non-purchase decision gets purchase-cost questions the advisers cannot change: {framed['next_action']!r}")
    assert_corrected(alone.run.status != "awaiting_input", "A question-only meeting stalls at intake asking for priced options")


@finding("vision-gap-1")
def test_production_meetings_include_an_exchange_between_advisers(factory):
    meeting = run_simulated(factory, lambda provider, request, n: None, suffix="vg1")
    exchanged = [request for request in meeting.requests()
                 if request.stage not in {"intake", "proposal", "synthesis", "audit"} and request.peer_outputs]
    assert meeting.report is not None and len(meeting.requests("proposal")) == 3
    assert_corrected(exchanged, "Production runs no debate: no adviser ever sees, rebuts or revises against another adviser's position")
    configuration = {**run_configuration(Settings(), "simulated"), "discussion_policy": protocol.policy_descriptor("bounded_debate")}
    debate = seed(factory, config=configuration, suffix="vg1_debate")
    drain(factory)
    with factory() as session:
        stopped = session.get(Run, debate).stop_reason
        stages = set(session.scalars(select(Step.stage).where(Step.run_id == debate)))
    assert_corrected(stopped not in {"unsupported_stage", "discussion_policy_incompatible"} and stages & {"critique", "evidence_review", "revision"},
                     f"The debate stages exist only in the experiments runner: production refuses a debate policy ({stopped})")


@finding("exports-read-adapters-2")
def test_an_export_states_the_question_and_the_criteria(factory):
    report = run_simulated(factory, suffix="era2").report
    markdown = render_saved_report(report, "markdown", title="Choose a workshop label system", sources=[])[0].decode().replace("\\", "")
    brief = meeting_brief()
    assert "Choose a workshop label system" in markdown
    assert_corrected(brief.question in markdown, "The export never states the decision question")
    missing = [item.description for item in brief.hard_requirements if item.description not in markdown]
    assert_corrected(not missing, f"The export labels requirement rows by internal id; their wording never appears: {missing}")


@finding("exports-read-adapters-3")
def test_a_saved_report_stays_readable_after_a_decision_rule_change(factory, tmp_path, monkeypatch):
    brief = labels_case().model_dump(mode="json")
    brief["options"] = [brief["options"][2], brief["options"][0], brief["options"][1]]
    meeting = run_simulated(factory, brief=DraftBrief.model_validate(brief), suffix="era3")
    with api_client(factory, tmp_path) as client:
        before = client.get(f"/api/runs/{meeting.run_id}/report")
        assert before.status_code == 200, before.text
        assert "status_quo" in (before.json()["decision_insights"].get("cost_frontier_option_ids") or [])
        original = insights.cost_comparison
        # Release N+1, exactly as e2e-dynamic-run-2 recommends: the status quo is a baseline, not a contender.
        monkeypatch.setattr(insights, "cost_comparison", lambda required, comparisons: original(required, [row for row in comparisons if row.get("role") != "status_quo"]))
        after = client.get(f"/api/runs/{meeting.run_id}/report")
        snapshot = client.get(f"/api/runs/{meeting.run_id}/snapshot")
        calculation = client.get(f"/api/runs/{meeting.run_id}/calculations/{before.json()['calculations'][0]['id']}", params={"report_id": before.json()["id"]})
        export = client.post(f"/api/runs/{meeting.run_id}/exports", json={"command_id": str(uuid4()), "report_id": before.json()["id"], "format": "markdown"})
    # The audit's symptom is 503 on the report and snapshot and 409 on the calculation and export; anything else is a
    # broken arrangement, never the expected failure.
    assert after.status_code in {200, 503} and snapshot.status_code in {200, 503}, (after.text, snapshot.text)
    assert calculation.status_code in {200, 409} and export.status_code in {200, 409}, (calculation.text, export.text)
    assert_corrected(after.status_code == 200 and after.json() == before.json(),
                     f"A decision-rule change makes the saved report unreadable (GET report returns {after.status_code})")
    assert_corrected(snapshot.status_code == 200 and snapshot.json()["report"] == before.json() and calculation.status_code == 200
                     and export.status_code == 200 and export.json()["status"] == "ready",
                     f"A decision-rule change makes the saved report's snapshot, calculation or export unavailable ({snapshot.status_code}, "
                     f"{calculation.status_code}, {export.status_code})")
