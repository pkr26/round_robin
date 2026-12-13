"""Register checks: what the owner sees, answers and supplies.

Class (b) findings, superseded by the room, the Frame and the memo; each check
runs the real API and pipeline against a private database.
"""

from __future__ import annotations

import hashlib
import json
from uuid import uuid4

from audit_register import assert_corrected, finding
from register_support import api_client, drain, factory, meeting_brief, run_simulated, seed  # noqa: F401
from round_robin.reports.exports import render_saved_report
from round_robin.schemas.briefs import DraftBrief


@finding("docs-product-plans-2")
def test_the_meeting_minutes_show_each_advisers_position(factory, tmp_path):
    markers = {"openai": "MINUTES-OPENAI-PREFERS-A", "anthropic": "MINUTES-ANTHROPIC-PREFERS-B", "google": "MINUTES-GOOGLE-UNDECIDED"}
    picks = {"openai": "option_a", "anthropic": "option_b", "google": None}

    def script(provider, request, n):
        if request.stage == "proposal":
            return {"summary": f"{markers[provider]}: my position on this decision.", "recommendation_option_id": picks[provider]}
        return None

    meeting = run_simulated(factory, script, suffix="dpp2")
    report = meeting.report
    markdown = render_saved_report(report, "markdown", title="Choose a workshop label system", sources=[])[0].decode()
    with api_client(factory, tmp_path) as client:
        snapshot = client.get(f"/api/runs/{meeting.run_id}/snapshot").text
    shown = {surface: [provider for provider, marker in markers.items() if marker in text]
             for surface, text in (("report", json.dumps(report)), ("markdown", markdown), ("snapshot", snapshot))}
    assert_corrected(all(len(found) == 3 for found in shown.values()),
                     f"No report, export or screen shows the advisers' positions; a split panel looks like a single pick: {shown}")


@finding("gap-owner-participation-1")
def test_the_owners_clarification_answer_is_recorded_and_never_asked_again(factory, tmp_path):
    deadline = "2099-01-31"
    question = f"Can Option A's supplier commit in writing to delivery before your {deadline} deadline?"
    answer = "Supplier A confirmed by phone on 2026-11-28 that it can deliver by 2099-01-15."
    body = meeting_brief().model_dump(mode="json")
    body["deadline"] = deadline
    body["hard_requirements"].append({"id": "requirement_server_deadline", "description": f"Complete by {deadline}; obtain a committed supplier schedule.",
                                      "origin": "user_supplied", "metric": "manual", "operator": "manual"})

    def script(provider, request, n):
        if request.stage == "intake" and n == 1:
            return {"questions": [question]}
        return None

    meeting = run_simulated(factory, script, brief=DraftBrief.model_validate(body), suffix="gop1")
    run = meeting.run
    assert run.status == "awaiting_input", run.status
    answered = json.loads(json.dumps(run.input_snapshot))
    answered["user_facts"] = [*answered["user_facts"], answer]
    with api_client(factory, tmp_path) as client:
        confirmed = client.post(f"/api/runs/{meeting.run_id}/clarifications", json={"command_id": str(uuid4()), "expected_run_version": run.version, "brief": answered})
        assert confirmed.status_code == 200, confirmed.text
    drain(factory, meeting.registry)
    report = meeting.report
    asked_again = [item["question"] for item in report["next_evidence"] if "Option A" in item["question"] and deadline in item["question"]]
    citable = [request for request in meeting.requests("proposal") if any(answer in json.dumps(item) for item in request.evidence)]
    assert_corrected(not asked_again, f"The report asks the owner again what they already answered: {asked_again}")
    assert_corrected(citable, "The owner's answer reaches advisers only as anonymous, uncitable brief text, with no Q&A record")


def upload(client, meeting_id, revision, text, name):
    body = text.encode()
    return client.post(f"/api/meetings/{meeting_id}/uploads", content=body, headers={
        "content-type": "text/plain", "x-command-id": str(uuid4()), "x-expected-revision": str(revision),
        "x-filename": name, "x-content-sha256": hashlib.sha256(body).hexdigest()})


@finding("prior-audit-recheck-a-2")
def test_an_ordinary_supplier_file_fits_the_advertised_upload_limit(factory, tmp_path):
    with api_client(factory, tmp_path) as client:
        meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).json()
        text = ("Line item: installation, delivery and support terms for the quoted label printer. " * 700)[:50 * 1024]
        stored = upload(client, meeting["id"], meeting["draft_revision"], text, "supplier-quote.txt")
        assert stored.status_code == 201, stored.text
        brief = dict(meeting["draft"], selected_attachment_ids=[stored.json()["id"]])
        saved = client.patch(f"/api/meetings/{meeting['id']}/draft", json={"command_id": str(uuid4()), "expected_revision": meeting["draft_revision"], "brief": brief})
        assert saved.status_code == 200, saved.text
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": saved.json()["revision"], "mode": "simulated"})
        assert quote.status_code == 200, quote.text
        blockers = quote.json()["blockers"]

        fresh = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).json()
        for index in range(5):
            assert upload(client, fresh["id"], fresh["draft_revision"], f"Quote revision {index}: total 1600.", f"quote-{index}.txt").status_code == 201
        sixth = upload(client, fresh["id"], fresh["draft_revision"], "Revised quote: total 1500.", "quote-revised.txt")
    assert_corrected(not [item for item in blockers if "passage" in item.lower()],
                     f"A 50 KiB supplier file, far under the advertised 1 MiB, is blocked at preflight: {blockers}")
    assert_corrected(sixth.status_code == 201, f"Five deselected uploads fill a quota that can never be freed: the sixth upload gets {sixth.status_code}")
