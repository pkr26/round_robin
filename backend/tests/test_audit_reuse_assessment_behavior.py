"""Offline follow-up lineage and owner attestation reproductions."""

from dataclasses import replace
from datetime import timedelta
import json
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_assessment_command_integrity_regressions import attestation, payload
from backend.tests.test_exhaustive_evidence_reuse import parent, preflight as reuse_preflight, start as reuse_start
from backend.tests.test_operations import prepared
from backend.tests.test_orchestration import drain, elapse_retry_wait, factory
from round_robin.api import assessments
from round_robin.database.models import Run, Step, utcnow
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.research.reuse import claim_packet, persist_claims
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.worker.tasks import execute_step


def _start_run(client, meeting):
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    return started.json()["id"]


def _follow_up(client, meeting, parent_id, brief, selections=()):
    route = f"/api/meetings/{meeting['id']}"
    prepared = client.post(f"{route}/follow-ups", json=command(
        parent_run_id=parent_id, expected_draft_revision=meeting["draft_revision"], brief=brief,
    ))
    assert prepared.status_code == 201, prepared.text
    revision = prepared.json()["draft_revision"]
    quote = client.post(f"{route}/preflight", json=command(
        expected_draft_revision=revision, selected_parent_items=list(selections),
    ))
    assert quote.status_code == 200, quote.text
    return revision, quote.json()


def _start_follow_up(client, meeting, revision, quote):
    kwargs = {}
    if quote["parent_replacement"] is not None:
        kwargs["replace_parent_run_version"] = quote["parent_replacement"]["version"]
    started = client.post(f"/api/meetings/{meeting['id']}/runs",
                          json=command(expected_draft_revision=revision, preflight_id=quote["id"], **kwargs))
    assert started.status_code == 202, started.text
    return started.json()


def _target(client, run_id, kind="requirement", option_id="option_a"):
    response = client.get(f"/api/runs/{run_id}/assessments")
    assert response.status_code == 200, response.text
    page = response.json()
    selected = next(row for row in page["targets"] if row["target_type"] == kind and row["option_id"] == option_id)
    return {
        "expected_run_version": page["run_version"],
        **{name: selected[name] for name in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")},
    }


def _pending_stage(factory, run_id, stage):
    for _ in range(12):
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            pending = session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "pending")).all()
        for step in pending:
            if step.stage == stage:
                return step.id
            elapse_retry_wait(factory, step.id)
            assert execute_step(step.id, session_factory=factory)["status"] == "persisted"
    pytest.fail(f"Synthetic meeting did not reach {stage}")


def _quote_selection(item, kind="evidence"):
    return {"id": item["id"], "kind": kind, "version": item.get("version", 1), "sha256": item["sha256"]}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-1")
def test_reuse_lineage_assessments_1(client, application, monkeypatch):
    at = utcnow()
    local_day = at.astimezone(ZoneInfo("America/Phoenix")).date()
    initial_expiry = (local_day + timedelta(days=3)).isoformat()
    renewed_expiry = (local_day + timedelta(days=45)).isoformat()

    def brief_with_expiry(expiry):
        brief = sample_brief().model_dump(mode="json")
        brief["deadline"] = None
        for option in brief["options"]:
            for line in option["cost_components"]:
                line["quote_valid_until"] = expiry
        return brief

    meeting = create(client, brief_with_expiry(initial_expiry))
    parent_id = _start_run(client, meeting)
    sessions = application.state.session_factory
    drain(sessions)
    sources = client.get(f"/api/runs/{parent_id}/sources")
    assert sources.status_code == 200
    saved_quote = next(row for row in sources.json()["items"] if row.get("original_alias") == "passage_offer_a")
    assert initial_expiry in saved_quote["text"]
    revision, quote = _follow_up(client, meeting, parent_id, brief_with_expiry(renewed_expiry),
                                 [_quote_selection(saved_quote)])
    child = _start_follow_up(client, meeting, revision, quote)
    drain(sessions)
    child_id = child["id"]
    imports = client.get(f"/api/runs/{child_id}/sources")
    assert imports.status_code == 200
    copied = next(row for row in imports.json()["items"] if row["sha256"] == saved_quote["sha256"])
    assert copied["id"] != saved_quote["id"] and copied["text"] == saved_quote["text"]

    monkeypatch.setattr(assessments, "utcnow", lambda: at + timedelta(days=10))

    def record(run_id, source):
        values = _target(client, run_id)
        values["reference_ids"] = [source]
        return client.post(f"/api/runs/{run_id}/assessments", json=command(
            **values, result="pass", attestation="I checked the quoted setup information.",
        ))

    control = record(parent_id, saved_quote["id"])
    assert control.status_code == 409 and control.json()["error"]["code"] == "assessment_quote_expired"
    carried = record(child_id, copied["id"])
    if carried.status_code == 201 and any(
        item["reference_ids"] == [copied["id"]] and item["result"] == "pass" for item in carried.json()["current_items"]
    ):
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-1", "The child accepted the same expired quote the parent refused",
        )
    assert carried.status_code == 409 and carried.json()["error"]["code"] == "assessment_quote_expired"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-3")
def test_reuse_lineage_assessments_3(client, application):
    sessions = application.state.session_factory
    run_id = _start_run(client, create(client))
    _pending_stage(sessions, run_id, "audit")
    with sessions.begin() as session:
        saved = session.get(Run, run_id)
        saved.input_snapshot = {**saved.input_snapshot, "revision": 0}
    drain(sessions)
    snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    assert snapshot.status_code == 200, snapshot.text
    redacted = snapshot.json()["report"]
    assert snapshot.json()["brief"] is None and redacted["comparison"] == []
    assert redacted["execution_status"] == "failed" and redacted["stop_reason"] == "invalid_frozen_inputs"

    values = _target(client, run_id)
    values["reference_ids"] = values["reference_ids"][:1]
    response = client.post(f"/api/runs/{run_id}/assessments", json=command(
        **values, result="unknown", attestation="The saved quote does not establish this condition.",
    ))
    latest = client.get(f"/api/runs/{run_id}/report")
    assert latest.status_code == 200, latest.text
    current = latest.json()
    if response.status_code == 201 and current["version"] == redacted["version"] + 1 and current["comparison"]:
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-3", "An attestation republished comparison details from a deliberately redacted run",
        )
    assert response.status_code in {409, 422}, response.text
    assert response.json()["error"]["command_outcome"] == "not_committed"
    assert current == redacted


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-4")
def test_reuse_lineage_assessments_4(parent):
    app, _, saved_run, _, selected, evidence, original, _ = parent
    correction = "The supplier's revised quote includes a USD 240 installation fee."
    with app.state.session_factory.begin() as session:
        run = session.get(Run, saved_run["id"])
        step = Step(id="step_corrected_quote", run_id=run.id, stage="synthesis", role_slot_id="revision",
                    provider="anthropic", status="succeeded")
        session.add(step)
        session.flush()
        claims = persist_claims(session, run, step, {"claims": [{
            "alias": "new_claim_1", "predecessor_id": original["id"], "kind": "fact",
            "evidence_status": "supported", "reference_ids": [evidence["id"]], "proposition": correction,
        }]}, {evidence["id"], original["id"]})["claims"]
        assert claims[0]["predecessor_id"] == original["id"]

    with TestClient(app) as client:
        listed = client.get(f"/api/runs/{saved_run['id']}/claims")
        assert listed.status_code == 200
        claim_ids = {item["id"] for item in listed.json()["items"]}
        assert claims[0]["id"] in claim_ids
        quoted = reuse_preflight(client, parent, [selected[1]])
        if quoted.status_code == 409:
            assert "supersed" in quoted.text.lower()
            return
        assert quoted.status_code == 200
        started, _ = reuse_start(client, parent, quoted.json())
        if started.status_code == 409:
            assert "supersed" in started.text.lower()
            return
        assert started.status_code == 202, started.text

    with app.state.session_factory() as session:
        run = session.get(Run, started.json()["id"])
        imported = claim_packet(session, run, imported_only=True)
    inherited = [item for item in imported if item["proposition"] == original["proposition"]]
    if inherited and not any(item.get("superseded") or item.get("superseded_by") for item in inherited):
        if not any(item["proposition"] == correction for item in imported):
            raise AuditBehaviorFailure(
                "reuse-lineage-assessments-4", "The follow-up received the obsolete claim without its correction or supersession",
            )
    assert all(item.get("superseded") or item.get("superseded_by") for item in inherited)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-5")
def test_reuse_lineage_assessments_5(client, application):
    concern = "The quote omits the promised calibration bench delivery date."
    meeting = create(client)
    parent_id = _start_run(client, meeting)
    sessions = application.state.session_factory
    captured = []

    class RecordFollowUpInputs(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.run_id == parent_id and request.stage == "proposal" and self.provider == "anthropic":
                output = result.output.model_copy(update={"objections": [DiscussionObjection(
                    alias="new_objection_1", severity="material", concern=concern, option_id="option_a",
                    reference_ids=[request.evidence[0]["id"]],
                )]})
                return replace(result, output=output)
            if request.run_id != parent_id and request.stage in {"proposal", "synthesis", "audit"}:
                captured.append(request.packet())
            return result

    registry = {provider: RecordFollowUpInputs(provider) for provider in ("openai", "anthropic", "google")}
    drain(sessions, registry)
    before = client.get(f"/api/runs/{parent_id}/report")
    assert before.status_code == 200, before.text
    old_report = before.json()
    assert any(issue["concern"] == concern and issue["status"] == "open" for issue in old_report["issues"])
    sources = client.get(f"/api/runs/{parent_id}/sources")
    assert sources.status_code == 200
    passage = sources.json()["items"][0]
    revision, quote = _follow_up(client, meeting, parent_id, meeting["draft"], [_quote_selection(passage)])
    next_run = _start_follow_up(client, meeting, revision, quote)
    child_id = next_run["id"]
    drain(sessions, registry)
    again = client.get(f"/api/runs/{child_id}/report")
    assert again.status_code == 200, again.text
    assert again.json()["parent_report_id"] == old_report["id"]
    assert any(packet["stage"] == "proposal" for packet in captured)
    visible = any(concern in json.dumps(packet) for packet in captured)
    if not visible:
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-5", "No follow-up adviser received the parent's unresolved material objection",
        )
    assert any(concern in json.dumps(packet) for packet in captured if packet["stage"] == "proposal")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-6")
def test_reuse_lineage_assessments_6(client, application):
    meeting = create(client)
    parent_id = _start_run(client, meeting)
    sessions = application.state.session_factory
    drain(sessions)
    revision, quote = _follow_up(client, meeting, parent_id, meeting["draft"])
    child = _start_follow_up(client, meeting, revision, quote)
    first_child = child["id"]
    assert child["parent_run_id"] == parent_id
    _pending_stage(sessions, first_child, "proposal")
    draft_route = f"/api/meetings/{meeting['id']}/draft"
    edited = client.patch(draft_route, json=command(
        expected_revision=revision, brief={**meeting["draft"], "title": "Revised calibration comparison"},
    ))
    assert edited.status_code == 200, edited.text
    next_revision = edited.json()["revision"]
    next_quote = client.post(f"/api/meetings/{meeting['id']}/preflight",
                             json=command(expected_draft_revision=next_revision))
    assert next_quote.status_code == 200, next_quote.text
    confirmation = next_quote.json()["parent_replacement"]
    second = _start_follow_up(client, meeting, next_revision, next_quote.json())
    with sessions() as session:
        active = session.get(Run, first_child).status
    if confirmation is None and second["parent_run_id"] == parent_id and active == "running":
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-6", "A new start kept the old lineage and bypassed confirmation for the active follow-up",
        )
    assert confirmation is not None
    assert second["parent_run_id"] == first_child and active in {"cancel_requested", "cancelled"}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-7")
def test_reuse_lineage_assessments_7(attestation):
    _, run_id, client = attestation
    route = f"/api/runs/{run_id}/assessments"
    checked = payload(client, run_id, "option_costs")
    support = client.post(route, json=checked)
    assert support.status_code == 201, support.text
    original, = [row for row in support.json()["current_items"] if row["target_type"] == "option_costs"]
    assert original["result"] == "supported"
    target = _target(client, run_id, "option_costs", option_id=original["option_id"])
    withdrawn = client.post(route, json=command(
        **target, result="unknown", attestation="The installation fee is missing, so I withdraw my earlier check.",
    ))
    current = client.get(route)
    assert current.status_code == 200
    items = [row for row in current.json()["current_items"] if row["target_hash"] == original["target_hash"]]
    if withdrawn.status_code == 409 and withdrawn.json()["error"]["code"] == "assessment_cost_incomplete":
        assert len(items) == 1 and items[0]["id"] == original["id"]
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-7", "The owner could not withdraw a mistaken cost attestation",
        )
    assert withdrawn.status_code == 201, withdrawn.text
    assert not any(row["result"] == "supported" for row in items)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-8")
def test_reuse_lineage_assessments_8(parent):
    app, _, saved_run, _, selections, _, original, _ = parent
    assert original["evidence_status"] == "supported"
    with TestClient(app) as client:
        quoted = reuse_preflight(client, parent, selections)
        assert quoted.status_code == 200, quoted.text
        assert len(quoted.json()["reuse_manifest"]) == 2
        started, _ = reuse_start(client, parent, quoted.json())
        assert started.status_code == 202, started.text
        child_id = started.json()["id"]
        assert started.json()["parent_run_id"] == saved_run["id"]
        sources = client.get(f"/api/runs/{child_id}/sources")
        assert sources.status_code == 200
        imported_source = next(row for row in sources.json()["items"] if row["sha256"] == selections[0]["sha256"])

    with app.state.session_factory() as session:
        copied, = claim_packet(session, session.get(Run, child_id), imported_only=True)
    assert copied["proposition"] == original["proposition"] and copied["reference_ids"] == [imported_source["id"]]
    if copied["evidence_status"] == imported_source["verification_status"] == "not_checked":
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-8", "A recently supported claim lost support even though its entire evidence was selected",
        )
    assert copied["evidence_status"] == "supported"
