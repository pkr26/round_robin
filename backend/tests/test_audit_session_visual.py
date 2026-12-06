import base64
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command, create
from backend.tests.test_deep_visual_routes import funded_visual_routes, improve_body, prepare, read
from backend.tests.test_hosted import hosted, session_client
from backend.tests.test_image_provider import image_configuration, pixels
from backend.tests.test_visual import visual_app
from round_robin.database.models import BudgetOperation
from round_robin.providers.images import HTTPImageProvider
from round_robin.visual.iterations import VisualLimit
from round_robin.visual.service import version_feedback_findings
from round_robin.worker.image_tasks import execute_image_operation


def _findings(count, severity, *, detail=""):
    return [
        {"id": f"layout_{index}", "description": f"Visual concern {index}: {detail}",
         "category": "observed_defect", "severity": severity}
        for index in range(count)
    ]


def _synthetic_worker(app, configuration, critique):
    requests = []

    def respond(request):
        path = request.url.path
        requests.append(path)
        if path.endswith(("/generations", "/edits")):
            color = "blue" if path.endswith("/generations") else "green"
            return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(pixels(color)).decode()}]})
        body = json.loads(request.content)
        is_anthropic = request.url.host == "api.anthropic.com"
        if is_anthropic:
            prompt = next(part["text"] for part in body["messages"][0]["content"] if part["type"] == "text")
        else:
            assert request.url.host == "generativelanguage.googleapis.com"
            prompt = body["contents"][0]["parts"][-1]["text"]
        context = json.loads(prompt).get("shared_prior_context") or {}
        result = json.dumps({"limitations": [], **critique(context)})
        if is_anthropic:
            return httpx.Response(200, json={
                "stop_reason": "end_turn", "content": [{"type": "text", "text": result}],
            })
        return httpx.Response(200, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": result}]}}],
        })

    registry = {
        name: HTTPImageProvider(name, configuration, transport=httpx.MockTransport(respond), api_key="synthetic")
        for name in ("openai", "anthropic", "google")
    }

    def execute(operation_id):
        return execute_image_operation(
            operation_id, session_factory=app.state.session_factory, provider_registry=registry,
            artifact_directory=app.state.settings.artifact_directory,
        )

    return execute, requests


def _review_queued_version(client, design, execute):
    view = read(client, design)
    assert len(view["pending_operations"]) == 2
    for operation in view["pending_operations"]:
        result = execute(operation["id"])
        assert result["status"] == "persisted", result
    view = read(client, design)
    assert view["versions"][-1]["coverage"]["complete"]
    assert view["pending_operations"] == []
    return view


def _generate_reviewed_design(client, design, execute):
    quote = prepare(client, design, "generate")
    response = client.post(f"/api/design-sessions/{design['id']}/improvements", json=improve_body(quote))
    assert response.status_code == 202, response.text
    assert execute(response.json()["accepted_operation_ids"][0])["status"] == "persisted"
    return _review_queued_version(client, design, execute)


def _edit_quote(client, design):
    response = client.post(f"/api/design-sessions/{design['id']}/preflight", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "action": "edit",
    })
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-3")
def test_visual_api_views_3(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes
    execute, requests = _synthetic_worker(
        app, image_configuration, lambda _: {"findings": _findings(
            20, "critical", detail="Recheck the layout against the frozen print requirements. " * 8,
        )},
    )
    before = _generate_reviewed_design(client, design, execute)
    parent = before["versions"][0]
    assert sum(len(review["findings"]) for review in parent["reviews"]) == 40
    quote = _edit_quote(client, before)
    if quote["blockers"]:
        assert read(client, design)["state"]["submission_count"] == before["state"]["submission_count"]
        return
    body = improve_body(quote, target=parent["id"])
    endpoint = f"/api/design-sessions/{design['id']}/improvements"
    response = client.post(endpoint, json=body)
    assert response.status_code in {202, 409}, response.text
    if response.status_code == 409:
        assert response.json()["error"]["message"]
        assert read(client, design)["state"]["submission_count"] == before["state"]["submission_count"]
        return

    operation_id = response.json()["accepted_operation_ids"][0]
    observed = execute(operation_id)
    after = read(client, design)
    edit_requests = [path for path in requests if path.endswith("/edits")]
    if edit_requests:
        assert len(edit_requests) == 1
        assert observed["status"] == "persisted"
        assert after["versions"][-1]["parent_version_id"] == parent["id"]
        return

    with app.state.session_factory() as session:
        charge = session.get(BudgetOperation, operation_id)
        if charge is not None and charge.status == "unknown":
            raise AuditBehaviorFailure(
                "visual-api-views-3", "Locally rejected edit without an HTTP request created unknown exposure",
            )
        assert charge is None or (charge.settled_usd is not None and Decimal(charge.settled_usd) == 0)
    assert after["state"]["submission_count"] == before["state"]["submission_count"]
    assert after["state"]["request_count"] == before["state"]["request_count"]


@pytest.fixture
def reviewed_visual_child(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes

    def critique(context):
        if not context:
            return {"findings": _findings(14, "material")}
        targets = [entry["id"] for entry in context["regression_targets"] if entry["kind"] == "prior_finding"]
        return {
            "findings": _findings(12, "minor"),
            "regression_checks": [
                {"target_id": target, "result": "resolved" if index < 11 else "persistent",
                 "reason": "Compared the current and prior visual versions."}
                for index, target in enumerate(targets)
            ],
        }

    execute, requests = _synthetic_worker(app, image_configuration, critique)
    first = _generate_reviewed_design(client, design, execute)
    endpoint = f"/api/design-sessions/{design['id']}/improvements"
    first_edit = client.post(endpoint, json=improve_body(prepare(client, first, "edit"), target=first["versions"][-1]["id"]))
    assert first_edit.status_code == 202, first_edit.text
    assert execute(first_edit.json()["accepted_operation_ids"][0])["status"] == "persisted"
    second = _review_queued_version(client, design, execute)
    child = second["versions"][-1]
    assert child["regression_review"]["complete"]
    assert len(child["regression_review"]["unresolved_blockers"]) == 17
    assert sum(len(review["findings"]) for review in child["reviews"]) == 24
    assert len(requests) == 6
    return client, design, endpoint, second, child


CUMULATIVE_FINDING_BOUND = "Prior findings exceed the faithfully bounded regression context"


def _check_third_edit(client, design, endpoint, second, child):
    quote = _edit_quote(client, second)
    if quote["blockers"]:
        assert read(client, design)["state"]["submission_count"] == second["state"]["submission_count"]
        return
    body = improve_body(quote, target=child["id"])
    try:
        result = client.post(endpoint, json=body)
    except VisualLimit as error:
        origin = error.__traceback__
        while origin.tb_next is not None:
            origin = origin.tb_next
        if origin.tb_frame.f_code is not version_feedback_findings.__code__ or str(error) != CUMULATIVE_FINDING_BOUND:
            raise
        raise AuditBehaviorFailure("SESSION-EVAL-02", "An unhandled cumulative finding bound prevents the third edit") from error
    assert result.status_code in {202, 409}, result.text
    if result.status_code == 409:
        assert result.json()["error"]["message"]
        assert read(client, design)["state"]["submission_count"] == second["state"]["submission_count"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-EVAL-02")
def test_session_eval_02(reviewed_visual_child):
    _check_third_edit(*reviewed_visual_child)


@pytest.mark.parametrize("injected", [RuntimeError("Unrelated request failure"), VisualLimit(CUMULATIVE_FINDING_BOUND)])
def test_third_edit_surfaces_unrelated_server_errors(monkeypatch, reviewed_visual_child, injected):
    from round_robin.api import visual

    def reject_preflight(*args):
        raise injected

    monkeypatch.setattr(visual, "consume_visual_preflight", reject_preflight)
    with pytest.raises(type(injected)) as caught:
        _check_third_edit(*reviewed_visual_child)
    assert caught.value is injected


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-core-3")
def test_visual_core_3(funded_visual_routes, image_configuration):
    app, client, design, _, _ = funded_visual_routes

    def critique(context):
        findings = _findings(14, "material")
        if not context:
            return {"findings": findings}
        targets = context["regression_targets"]
        assert len(targets) == 28
        return {
            "findings": findings,
            "regression_checks": [
                {"target_id": target["id"], "result": "resolved",
                 "reason": "Checked the corrected layout against the parent."}
                for target in targets
            ],
        }

    execute, requests = _synthetic_worker(app, image_configuration, critique)
    first = _generate_reviewed_design(client, design, execute)
    parent = first["versions"][-1]
    assert len(parent["reviews"]) == 2
    assert sum(len(review["findings"]) for review in parent["reviews"]) == 28
    assert len(requests) == 3

    quote = _edit_quote(client, first)
    if not quote["blockers"]:
        endpoint = f"/api/design-sessions/{design['id']}/improvements"
        result = client.post(endpoint, json=improve_body(quote, target=parent["id"]))
        if result.status_code == 202:
            edit_id = result.json()["accepted_operation_ids"][0]
            assert execute(edit_id)["status"] == "persisted"
        else:
            assert result.status_code == 409 and result.json()["error"]["message"], result.text

    after_edit = read(client, design)
    if len(after_edit["versions"]) == 1:
        assert after_edit["state"]["submission_count"] == first["state"]["submission_count"]
        assert after_edit["pending_operations"] == []
        assert len(requests) == 3
        return

    current = after_edit["versions"][-1]
    assert current["parent_version_id"] == parent["id"]
    pending = after_edit["pending_operations"]
    assert len(pending) == 2 and all(operation["kind"] == "vision" for operation in pending)
    first_review, second_review = (operation["id"] for operation in pending)
    assert execute(first_review)["status"] == "persisted"
    partial = read(client, design)["versions"][-1]
    assert len(partial["reviews"]) == 1
    assert len(partial["reviews"][0]["findings"]) == 14
    assert len(partial["regression_review"]["pending_target_ids"]) == 28
    assert len(requests) == 5

    outcome = execute(second_review)
    reviewed = read(client, design)
    completed = reviewed["versions"][-1]
    if outcome["status"] == "blocked" and not completed["coverage"]["complete"]:
        assert len(requests) == 5
        assert {"id": second_review, "kind": "vision", "error": "VisualLimit"} in reviewed["operation_failures"]
        raise AuditBehaviorFailure(
            "visual-core-3", "42 current and pending ancestor findings prevent the second V2 critic from running",
        )
    assert outcome["status"] == "persisted"
    assert completed["coverage"]["complete"] and completed["regression_review"]["complete"]
    assert len(requests) == 6


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-renderers-native-3")
def test_visual_renderers_native_3(hosted, monkeypatch):
    from round_robin.api import visual

    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-renderer")
    calls = []

    def renderer_spy(source, *, viewport, actions):
        calls.append((source, viewport, actions))
        raise visual.IsolatedRendererRequired("External renderer is disabled in this test")

    monkeypatch.setattr(visual, "render_interface", renderer_spy)
    client, _, csrf, _ = session_client(hosted)
    with client:
        client.headers["x-csrf-token"] = csrf
        meeting = create(client)
        caps = client.get("/api/visual/capabilities")
        assert caps.status_code == 200, caps.text
        design = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
            mode="review_only", maximum_usd="0", brief={
                "purpose": "Review a synthetic layout", "audience": "Design reviewers",
                "domain": "native_interface", "width": 400, "height": 300,
            },
        ))
        if design.status_code == 404 and design.json()["error"]["code"] == "visual_disabled":
            assert not caps.json()["native_interface_enabled"] and not calls
            return
        assert design.status_code == 201, design.text
        source = "<main><h1>Sample layout</h1></main>"
        response = client.post(f"/api/design-sessions/{design.json()['id']}/native-interface", json=command(
            expected_revision=design.json()["revision"], source=source, actions=[],
        ))
        if response.status_code == 422 and response.json()["error"]["code"] == "native_render_failed":
            assert calls == [(source, (400, 300), [])]
            raise AuditBehaviorFailure("visual-renderers-native-3", "The hosted API delegates native source to the renderer")
        assert response.status_code == 404 and not calls, response.text
        assert not caps.json()["native_interface_enabled"]
