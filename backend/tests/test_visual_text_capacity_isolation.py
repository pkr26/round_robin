"""Visual execution leases must leave available text capacity usable."""

import base64
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
import json
from uuid import uuid4

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_orchestration import drain
from backend.tests.test_visual import upload_original, visual_app  # noqa: F401
from backend.tests.test_visual_review_regressions import create, execute, prepare
from round_robin import ops
from round_robin.database.models import BudgetOperation, Run, Step
from round_robin.database.visual_models import DesignOperation, DesignVersion
from round_robin.fixtures import sample_brief
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers import images


def fund_images(app, monkeypatch, tmp_path):
    from dataclasses import replace as _runtime_mode_replace
    from round_robin.orchestration import configuration as _runtime_mode_configuration
    monkeypatch.setattr(_runtime_mode_configuration, "settings", _runtime_mode_replace(_runtime_mode_configuration.settings, execution_mode="live"))
    configuration = synthetic_image_configuration()
    configuration.pop("supported_sizes")
    path = tmp_path / "image-configuration.json"
    path.write_text(json.dumps(configuration))
    with app.state.session_factory() as session:
        database_url = str(session.get_bind().url)
    monkeypatch.setenv("ROUND_ROBIN_DATABASE_URL", database_url)
    monkeypatch.setenv("ROUND_ROBIN_ARTIFACT_DIRECTORY", str(app.state.settings.artifact_directory))
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "1")
    monkeypatch.setenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", str(path))
    monkeypatch.delenv("ROUND_ROBIN_PROVIDER_CONFIG_FILE", raising=False)
    app.state.settings = replace(app.state.settings, paid_access_enabled=True)
    assert ops.main(["spend-lock", "--unlock", "--owner", "owner_local"]) == 0
    return images.load_image_configuration()


def queue_generation(client, meeting):
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    assert quote["blockers"] == []
    response = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"],
        "preflight_id": quote["id"], "intent": "Use the frozen brief",
    })
    assert response.status_code == 202, response.text
    return design, response.json()["accepted_operation_ids"][0]


def image_response():
    output = BytesIO()
    Image.new("RGB", (1024, 1024), "green").save(output, format="PNG")
    return httpx.Response(200, json={
        "data": [{"b64_json": base64.b64encode(output.getvalue()).decode()}],
    })


def run_text_meeting(app, client):
    created = client.post("/api/meetings", json={
        "command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json"),
    })
    assert created.status_code == 201, created.text
    meeting = created.json()
    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={
        "command_id": str(uuid4()), "expected_draft_revision": meeting["draft_revision"],
        "mode": "simulated",
    })
    assert quote.status_code == 200, quote.text
    started = client.post(f"/api/meetings/{meeting['id']}/runs", json={
        "command_id": str(uuid4()), "preflight_id": quote.json()["id"],
        "expected_draft_revision": meeting["draft_revision"],
    })
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    drain(app.state.session_factory)
    with app.state.session_factory() as session:
        run = session.get(Run, run_id)
        proposals = {
            step.provider: (step.status, step.error_code)
            for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))
        }
        return run.status, run.stop_reason, proposals


def assert_text_completed(outcomes):
    for status, reason, proposals in outcomes:
        assert (status, reason) == ("completed", "protocol_complete")
        assert proposals == {provider: ("succeeded", None) for provider in ("openai", "anthropic", "google")}


def test_healthy_inflight_image_leaves_text_capacity_for_both_owners(visual_app, monkeypatch, tmp_path):
    app, client, meeting, _ = visual_app
    configuration = fund_images(app, monkeypatch, tmp_path)
    _, operation_id = queue_generation(client, meeting)
    seen = {}

    def respond(request):
        with app.state.session_factory() as session:
            seen["operation_status"] = session.get(DesignOperation, operation_id).payload["status"]
        seen["outcomes"] = [run_text_meeting(app, client)]
        app.state.identity_provider = lambda request: "owner_unrelated"
        seen["outcomes"].append(run_text_meeting(app, client))
        return image_response()

    adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    result = execute(app, operation_id, "openai", adapter)
    assert seen["operation_status"] == "authorized"
    assert result["status"] == "persisted"
    assert_text_completed(seen["outcomes"])


@pytest.mark.parametrize("action", ["generation", "critique"])
def test_api_delete_inflight_visual_preserves_liability_and_other_owners_text(visual_app, monkeypatch, tmp_path, action):
    app, client, meeting, _ = visual_app
    configuration = fund_images(app, monkeypatch, tmp_path)
    seen = {}
    if action == "generation":
        design, operation_id = queue_generation(client, meeting)
        operation_ids = [operation_id]
    else:
        design = upload_original(client, create(client, meeting, mode="review_only", maximum="0.20"))
        quote = prepare(client, design, "review")
        assert quote["blockers"] == []
        response = client.post(f"/api/design-sessions/{design['id']}/reviews", json={
            "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"],
        })
        assert response.status_code == 202, response.text
        with app.state.session_factory() as session:
            critiques = {
                row.provider: row.id for row in session.scalars(select(DesignOperation).where(DesignOperation.session_id == design["id"]))
                if row.payload.get("kind") == "vision"
            }
        operation_ids = list(critiques.values())

    def delete_during_call():
        with app.state.session_factory() as session:
            seen["statuses"] = [session.get(DesignOperation, identity).payload["status"] for identity in operation_ids]
            ledger = [session.get(BudgetOperation, identity) for identity in operation_ids]
            seen["exposure"] = operations_exposure(ledger)
        seen["delete"] = client.request("DELETE", f"/api/meetings/{meeting['id']}", json={"command_id": str(uuid4())})

    if action == "generation":
        def respond(request):
            delete_during_call()
            return image_response()

        adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
        execute(app, operation_id, "openai", adapter)
    else:
        review = json.dumps({"findings": [], "limitations": []})

        def google_respond(request):
            delete_during_call()
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": review}]}}]})

        def anthropic_respond(request):
            adapter = images.HTTPImageProvider("google", configuration, api_key="synthetic", transport=httpx.MockTransport(google_respond))
            execute(app, critiques["google"], "google", adapter)
            return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": review}]})

        adapter = images.HTTPImageProvider("anthropic", configuration, api_key="synthetic", transport=httpx.MockTransport(anthropic_respond))
        execute(app, critiques["anthropic"], "anthropic", adapter)

    assert seen["statuses"] == ["authorized"] * len(operation_ids)
    assert seen["delete"].status_code == 200, seen["delete"].text
    with app.state.session_factory() as session:
        ledger = [session.get(BudgetOperation, identity) for identity in operation_ids]
        assert all(row is not None and row.status in {"reserved", "unknown"} for row in ledger)
        assert operations_exposure(ledger) == seen["exposure"] > Decimal("0")
        assert session.scalar(select(DesignVersion.id).where(DesignVersion.session_id == design["id"])) is None

    outcomes = [run_text_meeting(app, client)]
    app.state.identity_provider = lambda request: "owner_unrelated"
    outcomes.append(run_text_meeting(app, client))
    monkeypatch.delenv("ROUND_ROBIN_VISUAL_ENABLED")
    outcomes.append(run_text_meeting(app, client))
    assert_text_completed(outcomes)
