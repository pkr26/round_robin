"""Exercise owner reassessment of a completed discussion after policy changes."""

from copy import deepcopy

import pytest
from sqlalchemy import String, cast, select

from backend.tests.saved_report_fixtures import mark_report_pre_cutover
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_audit_saved_report_behavior import _download, _export, _publish
from backend.tests.test_orchestration import drain
from round_robin.api.auth import require_owner
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, ReportVersion, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.research import discussion


def _complete_cost_brief():
    brief = sample_brief().model_dump(mode="json")
    brief["deadline"] = None
    brief["hard_requirements"] = [requirement for requirement in brief["hard_requirements"] if requirement["metric"] == "total_cost"]
    brief["options"] = brief["options"][:2]
    for option, quote in zip(brief["options"], (("1000", "50"), ("1600", "20")), strict=True):
        upfront, monthly = quote
        option_id = option["id"]
        option["cost_components"] = [
            {
                "id": f"cost_{option_id}_{kind}", "label": kind, "kind": kind,
                "amount": amount, "currency": "USD", "frequency": frequency,
                "status": "included", "source_ref": f"quote_{option_id}",
            }
            for kind, amount, frequency in (
                ("upfront", upfront, "once"), ("recurring", monthly, "monthly"),
                ("installation", "0", "once"), ("maintenance", "0", "monthly"), ("tax_delivery", "0", "once"),
            )
        ]
    return brief


def _is_suitability_dissent(opening):
    return opening["origin"] == "dissent" and "suitab" in opening["concern"].lower()


def _suitability_dissent(report):
    issue = next((issue for issue in report["issues"] if _is_suitability_dissent(issue)), None)
    assert issue, "The completed native discussion must include a suitability dissent"
    assert issue["events"] and issue["events"][0]["disposition"] == "opened"
    return issue


def _change_opening_policy(monkeypatch):
    original = discussion._openings
    classified = []

    def openings(run, step, output):
        for opening in original(run, step, output):
            if _is_suitability_dissent(opening):
                classified.append(opening["id"])
                opening = {**opening, "severity": "material"}
            yield opening

    monkeypatch.setattr(discussion, "_openings", openings)
    return classified


def _publish_with_changed_policy(client, application):
    # A material unresolved dissent may yield a completed report with limitations.
    started = start(client, create(client, _complete_cost_brief()))
    assert started.status_code == 202
    run_id = started.json()["id"]
    drain(application.state.session_factory)
    response = client.get(f"/api/runs/{run_id}/report")
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["execution_status"] in {"completed", "completed_with_limitations"} and report["simulated"]
    return run_id, report


def _stored_report_bytes(application, report_id):
    with application.state.session_factory() as session:
        return session.execute(
            select(cast(ReportVersion.content, String)).where(ReportVersion.id == report_id)
        ).scalar_one()


def _provider_work(application, run_id):
    with application.state.session_factory() as session:
        return (
            session.execute(select(Attempt.id, Attempt.status).where(Attempt.run_id == run_id).order_by(Attempt.id)).all(),
            session.execute(select(BudgetOperation.id, BudgetOperation.status).where(
                BudgetOperation.run_id == run_id,
            ).order_by(BudgetOperation.id)).all(),
            session.execute(select(Outbox.id, Outbox.status).where(Outbox.run_id == run_id).order_by(Outbox.id)).all(),
        )


def _assessment_body(client, run_path):
    view = client.get(run_path + "/assessments")
    assert view.status_code == 200
    payload = view.json()
    target = next(
        item for item in payload["targets"]
        if item["target_type"] == "option_costs" and item["option_id"] == "option_a"
    )
    assert target["reference_ids"]
    return command(
        expected_run_version=payload["run_version"], result="supported",
        attestation="Synthetic owner attestation of every saved cost line for the first option.",
        **{key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")},
    )


def _assert_saved_surfaces(client, run_path, report):
    for suffix in ("report", f"reports/{report['version']}", "snapshot"):
        response = client.get(f"{run_path}/{suffix}")
        assert response.status_code == 200, f"Saved {suffix} returned HTTP {response.status_code}"
        body = response.json()
        assert (body["report"] if suffix == "snapshot" else body) == report
    assert client.get(run_path).json()["readiness"] == report["readiness"]
    assert _download(client, _export(client, report["run_id"], report, "json")).json() == report
    assert _download(client, _export(client, report["run_id"], report, "markdown")).content
    calculation_id = report["calculations"][0]["id"]
    response = client.get(f"{run_path}/calculations/{calculation_id}", params={"report_id": report["id"]})
    assert response.status_code == 200


def test_owner_reassessment_preserves_original_discussion_after_policy_upgrade(application, client, monkeypatch):
    run_id, report = _publish(client, application, _complete_cost_brief())
    original_issue = _suitability_dissent(report)
    assert original_issue["severity"] == "minor"
    run_path = f"/api/runs/{run_id}"
    original_bytes = _stored_report_bytes(application, report["id"])
    work = _provider_work(application, run_id)
    assert work[0], "The original simulated run must have real persisted attempts"
    classified = _change_opening_policy(monkeypatch)

    _assert_saved_surfaces(client, run_path, report)
    body = _assessment_body(client, run_path)
    with monkeypatch.context() as foreign_owner:
        foreign_owner.setitem(application.dependency_overrides, require_owner, lambda: "owner_other")
        assert client.post(run_path + "/assessments", json=body).status_code == 404
    accepted = client.post(run_path + "/assessments", json=body)
    assert accepted.status_code == 201, accepted.text
    assert not classified, "Saved reads and reassessment must preserve the published opening classification"

    result = accepted.json()
    assert result["report_version"] == report["version"] + 1
    attestation, = result["current_items"]
    assert attestation["run_id"] == run_id and attestation["actor_id"] == "owner_local"
    assert attestation["option_id"] == body["option_id"] and attestation["target_hash"] == body["target_hash"]
    assert attestation["reference_ids"] == body["reference_ids"]
    assert set(attestation["evidence_hashes"]) == set(body["reference_ids"])
    updated = client.get(run_path + f"/reports/{result['report_version']}")
    assert updated.status_code == 200
    new_report = updated.json()
    assert _suitability_dissent(new_report) == original_issue
    assert new_report["usage"] == report["usage"]
    assert attestation in new_report["evidence_assessments"]
    with application.state.session_factory() as session:
        event = session.execute(select(Event).where(Event.run_id == run_id, Event.event_type == "report.reassessed")).scalar_one()
        assert event.payload["inference_requests"] == 0
    assert _provider_work(application, run_id) == work
    assert client.get(run_path + f"/reports/{report['version']}").json() == report
    assert _stored_report_bytes(application, report["id"]) == original_bytes


def test_owner_can_attest_a_report_created_under_the_changed_policy(application, client, monkeypatch):
    classified = _change_opening_policy(monkeypatch)
    run_id, report = _publish_with_changed_policy(client, application)
    issue = _suitability_dissent(report)
    assert issue["severity"] == "material" and issue["id"] in classified
    run_path = f"/api/runs/{run_id}"
    original_bytes = _stored_report_bytes(application, report["id"])
    work = _provider_work(application, run_id)
    response = client.post(run_path + "/assessments", json=_assessment_body(client, run_path))
    assert response.status_code == 201, response.text
    updated = client.get(run_path + f"/reports/{response.json()['report_version']}")
    assert updated.status_code == 200
    assert _suitability_dissent(updated.json()) == issue
    assert _provider_work(application, run_id) == work
    assert _stored_report_bytes(application, report["id"]) == original_bytes


def test_prejournal_reassessment_keeps_original_discussion_for_successive_attestations(application, client, monkeypatch):
    run_id, report = _publish(client, application, _complete_cost_brief())
    assert _suitability_dissent(report)["severity"] == "minor"
    assert all(issue["status"] == "open" and len(issue["events"]) == 1 for issue in report["issues"])
    content = select(Step.id, cast(Step.result_json, String)).where(
        Step.run_id == run_id, Step.status == "succeeded",
    ).order_by(Step.id)
    with application.state.session_factory.begin() as session:
        committed_bytes = session.execute(content).all()
        assert committed_bytes
        # Reconstruct a saved history from before the discussion journal.
        run = session.get(Run, run_id)
        run.configuration = {
            key: value for key, value in run.configuration.items()
            if key not in {"discussion_issues", "discussion_policy_version"}
        }
        receipts = session.scalars(select(Event).where(Event.run_id == run_id)).all()
        for receipt in receipts:
            if receipt.event_type == "content.committed":
                step = session.get(Step, receipt.payload["step_id"])
                assert step.status == "succeeded" and step.result_sha256 == receipt.payload["result_sha256"]
                step.result_sha256 = step.result_mac = None
                receipt.payload = {key: value for key, value in receipt.payload.items() if key != "result_sha256"}
            elif receipt.event_type == "discussion.obligation_recorded":
                session.delete(receipt)
        historical = session.get(ReportVersion, report["id"])
        steps = session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "succeeded")).all()
        # Pre-journal reports projected openings against the final saved inputs.
        issues = discussion.discussion_issues(run, steps)
        report = {**report, "issues": issues}
        historical.content = {**historical.content, "issues": issues}
        mark_report_pre_cutover(session, historical)

    original_bytes = _stored_report_bytes(application, report["id"])
    assert _suitability_dissent(report)["severity"] == "minor"
    with application.state.session_factory() as session:
        historical = session.get(ReportVersion, report["id"])
        assert historical.content_sha256 is None and historical.content_mac
        steps = session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "succeeded")).all()
        assert steps and all(step.result_sha256 is None and step.result_mac for step in steps)
        run = session.get(Run, run_id)
        assert "discussion_issues" not in run.configuration and "discussion_policy_version" not in run.configuration
        assert session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "discussion.obligation_recorded")) is None
        assert session.execute(content).all() == committed_bytes
    work = _provider_work(application, run_id)
    assert work[0]
    classified = _change_opening_policy(monkeypatch)
    run_path = f"/api/runs/{run_id}"
    _assert_saved_surfaces(client, run_path, report)

    assessment_id = None
    for offset in (1, 2):
        response = client.post(run_path + "/assessments", json=_assessment_body(client, run_path))
        assert response.status_code == 201, response.text
        result = response.json()
        assert result["report_version"] == report["version"] + offset
        attestation, = result["current_items"]
        assert attestation["actor_id"] == "owner_local" and attestation["run_id"] == run_id
        assert attestation["supersedes_id"] == assessment_id
        assessment_id = attestation["id"]
        updated = client.get(run_path + f"/reports/{result['report_version']}")
        assert updated.status_code == 200, updated.text
        assert updated.json()["issues"] == report["issues"]
        assert updated.json()["usage"] == report["usage"]

    with application.state.session_factory() as session:
        publications = session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type == "report.reassessed",
        ).order_by(Event.sequence)).all()
        assert len(publications) == 2
        assert all(event.payload["inference_requests"] == 0 for event in publications)
        assert all(event.payload.get("pre_journal_discussion") is True for event in publications)
        assert session.execute(content).all() == committed_bytes
    assert _stored_report_bytes(application, report["id"]) == original_bytes
    assert client.get(run_path + f"/reports/{report['version']}").json() == report
    assert _provider_work(application, run_id) == work
    assert not classified


@pytest.mark.parametrize("damage", ("scope", "journal"))
def test_owner_reassessment_still_rejects_damaged_saved_discussion(application, client, monkeypatch, damage):
    _change_opening_policy(monkeypatch)
    run_id, report = _publish_with_changed_policy(client, application)
    issue = _suitability_dissent(report)
    assert issue["severity"] == "material"
    run_path = f"/api/runs/{run_id}"
    body = _assessment_body(client, run_path)
    original_bytes = _stored_report_bytes(application, report["id"])
    work = _provider_work(application, run_id)
    with application.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        if damage == "scope":
            configuration = deepcopy(run.configuration)
            saved = configuration["discussion_issues"]
            issues = saved.values() if isinstance(saved, dict) else saved
            saved_issue = next(item for item in issues if item["id"] == issue["id"])
            saved_issue["option_id"] = "option_outside_saved_run"
            run.configuration = configuration
        else:
            journal = session.scalars(select(Event).where(
                Event.run_id == run_id, Event.event_type == "discussion.obligation_recorded",
            )).all()
            opening, = [entry for entry in journal if entry.payload["event"]["id"] == issue["events"][0]["id"]]
            session.delete(opening)

    response = client.post(run_path + "/assessments", json=body)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["command_outcome"] == "not_committed"
    with application.state.session_factory() as session:
        assert session.get(Run, run_id).report_version == report["version"]
        assert session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "evidence.attestation_recorded")) is None
    assert _provider_work(application, run_id) == work
    assert _stored_report_bytes(application, report["id"]) == original_bytes
