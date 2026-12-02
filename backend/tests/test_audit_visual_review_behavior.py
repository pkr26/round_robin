import base64
import json

import httpx
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command
from backend.tests.test_deep_visual_routes import execute, funded_visual_routes, improve_body, prepare, read
from backend.tests.test_image_provider import image_configuration, pixels
from backend.tests.test_orchestration import drain, seed
from backend.tests.test_visual import visual_app
from round_robin.database.models import Run, Step
from round_robin.database.visual_models import DesignOperation
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.images import HTTPImageProvider
from round_robin.visual.feedback import regression_summary
from round_robin.visual.schemas import Critique, RegressionCheck
from round_robin.worker.image_tasks import execute_image_operation
from round_robin.worker.tasks import execute_step


def _make_operation(client, design, action, *, target=None, dispositions=None):
    quote = prepare(client, design, action)
    result = client.post(f"/api/design-sessions/{design['id']}/improvements", json=improve_body(
        quote, target=target, dispositions=dispositions,
    ))
    assert result.status_code == 202, result.text
    return result.json()["accepted_operation_ids"][0]


@pytest.mark.audit_case("visual-core-4")
def test_visual_core_4(funded_visual_routes):
    app, client, design, requests, hooks = funded_visual_routes
    factory = app.state.session_factory
    run_id = seed(factory, suffix="core_while_visual")

    def advance():
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            advance_run(session, run)

    operation = _make_operation(client, design, "generate")
    observed, proposals, progress = [], [], {}

    def while_visual_in_flight():
        with factory() as session:
            progress["image_status"] = session.get(DesignOperation, operation).payload["status"]
            progress["different_owner"] = session.get(Run, run_id).owner_id != "owner_local"
        advance()
        with factory() as session:
            intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        progress["intake"] = execute_step(intake, session_factory=factory)["status"]
        with factory() as session:
            proposals.extend(session.scalars(select(Step.id).where(
                Step.run_id == run_id, Step.stage == "proposal").order_by(Step.id)))
            pending = session.get(Step, proposals[0]).status == "pending" if proposals else False
        if pending:
            progress["proposal"] = execute_step(proposals[0], session_factory=factory)["status"]
        advance()
        observed.append(operation)

    hooks["generation"] = while_visual_in_flight
    execute(app, operation)
    assert observed == [operation] and sum(request["kind"] == "generation" for request in requests) == 1
    assert progress["image_status"] == "authorized" and progress["different_owner"]
    assert progress["intake"] == "persisted" and len(proposals) == 3
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        proposal_rows = [session.get(Step, identity) for identity in proposals]
        if run.stop_reason == "insufficient_independent_proposals" and sum(row.status == "skipped" for row in proposal_rows) >= 2:
            raise AuditBehaviorFailure("visual-core-4", "Another owner's in-flight visual request stopped healthy text proposals")
        assert run.status == "completed" and all(row.status == "succeeded" and row.calls == 1 for row in proposal_rows)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-core-5")
def test_visual_core_5():
    target = {"id": "finding_headline", "kind": "prior_finding", "description": "Headline is clipped", "severity": "critical"}

    def review(provider, outcome, receipt):
        return Critique(
            provider=provider, version_id="version_child", canonical_hash="a" * 64, receipt_id=receipt,
            regression_checks=[RegressionCheck(target_id=target["id"], result=outcome, reason="Checked the headline against the parent.")],
        )

    before = [review("anthropic", "regressed", "receipt_anthropic"), review("google", "resolved", "receipt_google")]
    control = regression_summary([target], before, ["anthropic", "google"])
    assert control["dispositions"][0]["status"] == "regressed"
    assert control["unresolved_blockers"] == [target["id"]]
    after = regression_summary(
        [target], [*before, review("anthropic", "resolved", "receipt_supplement")], ["anthropic", "google"],
    )
    if after["dispositions"][0]["status"] == "resolved" and not after["unresolved_blockers"]:
        raise AuditBehaviorFailure("visual-core-5", "One critic's later supplement erased its earlier regression")
    assert target["id"] in after["unresolved_blockers"]
    assert after["dispositions"][0]["status"] != "resolved"


def _reviewed_design(app, client, design, image_configuration, answer):
    requests = []

    def respond(provider, request):
        body = json.loads(request.content)
        if request.url.path.endswith(("/edits", "/generations")):
            colour = "green" if request.url.path.endswith("/edits") else "blue"
            requests.append((provider, "candidate"))
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels(colour)).decode()}]})
        if provider == "anthropic":
            text_block = next(item["text"] for item in body["messages"][0]["content"] if item["type"] == "text")
        else:
            text_block = body["contents"][0]["parts"][-1]["text"]
        context = json.loads(text_block).get("shared_prior_context")
        requests.append((provider, "critique"))
        text = json.dumps({"findings": [], "limitations": [], **answer(provider, context)})
        if provider == "anthropic":
            return httpx.Response(200, headers={"x-request-id": f"synthetic-critique-{len(requests)}"}, json={
                "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
            })
        return httpx.Response(200, headers={"x-request-id": f"synthetic-critique-{len(requests)}"}, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
        })

    adapters = {provider: HTTPImageProvider(
        provider, image_configuration, api_key="synthetic",
        transport=httpx.MockTransport(lambda request, name=provider: respond(name, request)),
    ) for provider in ("openai", "anthropic", "google")}

    def execute(operation):
        return execute_image_operation(
            operation, session_factory=app.state.session_factory, provider_registry=adapters,
            artifact_directory=app.state.settings.artifact_directory,
        )

    identity = _make_operation(client, design, "generate")
    assert execute(identity)["status"] == "persisted"
    original = read(client, design)
    assert len(original["pending_operations"]) == 2
    for queued in original["pending_operations"]:
        execute(queued["id"])
    return execute, requests, read(client, design)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-core-6")
def test_visual_core_6(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes
    limitation = "I could not see the supplied pixels and cannot assess this image."
    _, requests, reviewed = _reviewed_design(
        app, client, design, image_configuration, lambda provider, context: {"limitations": [limitation]},
    )
    assert len(requests) == 3
    candidate = reviewed["versions"][0]
    quote = client.post(f"/api/design-sessions/{design['id']}/preflight", json=command(
        expected_revision=reviewed["revision"], action="edit",
    ))
    assert quote.status_code == 200
    if quote.json()["blockers"]:
        assert not candidate["coverage"]["complete"]
        return
    edit = client.post(f"/api/design-sessions/{design['id']}/improvements", json=improve_body(
        quote.json(), target=candidate["id"],
    ))
    if candidate["coverage"]["complete"] and edit.status_code == 202:
        assert len(candidate["reviews"]) == 2
        assert all(review["limitations"] == [limitation] and not review["findings"] for review in candidate["reviews"])
        raise AuditBehaviorFailure("visual-core-6", "Two reviews saying they could not see the pixels passed the independent review gate")
    assert not candidate["coverage"]["complete"] and edit.status_code == 409


def _headline_finding(provider, severity="material"):
    return {
        "id": "finding_headline", "description": f"{provider} found the headline clipped.",
        "category": "observed_defect", "severity": severity, "view_index": 0,
    }


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-9")
def test_visual_api_views_9(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes

    def answer(provider, previous):
        assert previous is None
        if provider == "anthropic":
            return {"findings": [_headline_finding(provider)]}
        return {"limitations": ["The pixels were visually inspected and the exact headline was visible."]}

    _, requests, reviewed = _reviewed_design(app, client, design, image_configuration, answer)
    candidate = reviewed["versions"][0]
    assert candidate["coverage"]["complete"]
    finding, = [item for review in candidate["reviews"] for item in review["findings"]]
    assert finding["severity"] == "material"
    quote = client.post(f"/api/design-sessions/{design['id']}/preflight", json=command(
        expected_revision=reviewed["revision"], action="edit",
    ))
    assert quote.status_code == 200
    response = client.post(f"/api/design-sessions/{design['id']}/improvements", json=improve_body(
        quote.json(), target=candidate["id"], dispositions={},
    ))
    assert len(requests) == 3
    if response.status_code == 202:
        identity, = response.json()["accepted_operation_ids"]
        with app.state.session_factory() as session:
            payload = session.get(DesignOperation, identity).payload
        assert payload["edit_bundle"]["selected_findings"] == []
        raise AuditBehaviorFailure("visual-api-views-9", "The review accepted a material finding without any owner disposition before editing")
    assert response.status_code == 409
    assert not read(client, design)["pending_operations"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-3")
def test_visual_image_worker_3(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes
    scoped_target = []
    missed_target = "finding_candidate_typo"

    def answer(provider, prior):
        if prior is None:
            return {"findings": [_headline_finding(provider)]}
        targets = prior["regression_targets"]
        checks = [{"target_id": item["id"], "result": "resolved", "reason": "Compared the visible headline."} for item in targets]
        if provider == "anthropic":
            checks[0]["result"] = "regressed"
            scoped_target.append(checks[0]["target_id"])
            checks.append({"target_id": missed_target, "result": "uncertain", "reason": "Reference could not be resolved."})
            return {"findings": [_headline_finding(provider, "critical")], "regression_checks": checks}
        return {"regression_checks": checks}

    execute, requests, reviewed = _reviewed_design(app, client, design, image_configuration, answer)
    candidate = reviewed["versions"][0]
    assert candidate["coverage"]["complete"]
    owner_choices = {item["id"]: "address" for review in candidate["reviews"] for item in review["findings"]}
    edit = _make_operation(client, reviewed, "edit", target=candidate["id"], dispositions=owner_choices)
    assert execute(edit)["status"] == "persisted"
    next_design = read(client, design)
    for queued in next_design["pending_operations"]:
        execute(queued["id"])
    reported = read(client, design)
    assert len(requests) == 6 and len(scoped_target) == 1
    next_candidate = reported["versions"][-1]
    if (not any(review["provider"] == "anthropic" for review in next_candidate["reviews"])
            and any(item["error"] == "invalid_image_result" for item in reported["operation_failures"])):
        assert any(review["provider"] == "google" for review in next_candidate["reviews"])
        raise AuditBehaviorFailure("visual-image-worker-3", "One unmatched check discarded a valid critical pixel finding from the same response")
    assert any(
        review["provider"] == "anthropic" and any(finding["severity"] == "critical" for finding in review["findings"])
        for review in next_candidate["reviews"]
    )
    assert any(item["id"] == scoped_target[0] and item["status"] == "regressed"
               for item in next_candidate["regression_review"]["dispositions"])
