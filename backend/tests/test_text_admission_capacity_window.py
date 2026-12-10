"""Image capacity waits occur before a text meeting's active interval starts."""

from contextlib import contextmanager
from copy import deepcopy
import base64
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from uuid import uuid4

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain
from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_visual import upload_original, visual_app
from backend.tests.test_visual_review_regressions import create, execute, prepare
from round_robin.database.models import BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation
from round_robin.fixtures import sample_brief
from round_robin.orchestration import admission, budget, controller
from round_robin.orchestration.admission import lock_work_run, provider_capacity_available
from round_robin.orchestration.budget import active_elapsed, aware, operations_exposure
from round_robin.worker import image_tasks, tasks


def fund_images(app, monkeypatch, tmp_path):
    from dataclasses import replace as _runtime_mode_replace
    from round_robin.orchestration import configuration as _runtime_mode_configuration
    monkeypatch.setattr(_runtime_mode_configuration, "settings", _runtime_mode_replace(_runtime_mode_configuration.settings, execution_mode="live"))
    from round_robin import ops
    from round_robin.providers import images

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


def queue_generation(client, target):
    design = create(client, target)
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
    return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(output.getvalue()).decode()}]})


@contextmanager
def at(monkeypatch, instant):
    with monkeypatch.context() as patch:
        for module in (admission, budget, controller, image_tasks, tasks):
            patch.setattr(module, "utcnow", lambda: instant)
        yield


def meeting(client):
    response = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
    assert response.status_code == 201, response.text
    return response.json()


def reviews(app, client, target):
    design = upload_original(client, create(client, target, mode="review_only", maximum="0.20"))
    quote = prepare(client, design, "review")
    assert quote["blockers"] == []
    response = client.post(f"/api/design-sessions/{design['id']}/reviews", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"],
    })
    assert response.status_code == 202, response.text
    with app.state.session_factory() as session:
        return {row.provider: row.id for row in session.scalars(select(DesignOperation).where(
            DesignOperation.session_id == design["id"])) if row.payload.get("kind") == "vision"}


def start_text(client, *, clarification=False):
    brief = sample_brief().model_copy(update={"horizon_months": None}) if clarification else sample_brief()
    response = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief.model_dump(mode="json")})
    assert response.status_code == 201, response.text
    target = response.json()
    response = client.post(f"/api/meetings/{target['id']}/preflight", json={
        "command_id": str(uuid4()), "expected_draft_revision": target["draft_revision"], "mode": "simulated",
    })
    assert response.status_code == 200, response.text
    response = client.post(f"/api/meetings/{target['id']}/runs", json={
        "command_id": str(uuid4()), "preflight_id": response.json()["id"],
        "expected_draft_revision": target["draft_revision"],
    })
    assert response.status_code == 202, response.text
    return response.json()["id"]


def advance(factory, run_id):
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))


def ledger_snapshot(factory, operations):
    with factory() as session:
        return {identity: deepcopy({column.name: getattr(row, column.name) for column in row.__table__.columns})
                for identity in operations for row in [session.get(BudgetOperation, identity)]}


@pytest.mark.parametrize("scenario", ["three_providers", "two_anthropic"])
@pytest.mark.parametrize("deletion", ["during", "after"])
@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("resumed", [False, True])
def test_text_waits_in_queue_for_real_image_capacity_and_keeps_its_active_window(
    visual_app, monkeypatch, tmp_path, scenario, deletion, offset, resumed
):
    app, client, first, _ = visual_app
    factory = app.state.session_factory
    configuration = fund_images(app, monkeypatch, tmp_path)
    run_id, previous_active = None, 0
    if resumed:
        run_id = start_text(client, clarification=True)
        drain(factory)
        with factory() as session:
            run = session.get(Run, run_id)
            assert run.status == "awaiting_input" and run.active_started_at is None
            previous_active = active_elapsed(run)

    second = meeting(client)
    operation_providers, deletions, entered, results = {}, [], [], []
    critique = json.dumps({"findings": [], "limitations": []})

    def remove_both():
        for target in (first, second):
            response = client.request("DELETE", f"/api/meetings/{target['id']}", json={"command_id": str(uuid4())})
            assert response.status_code == 200, response.text
        deletions.append(True)

    def deepest(request, provider):
        entered.append(provider)
        with factory() as session:
            assert all(session.get(DesignOperation, identity).payload["status"] == "authorized"
                       for identity in operation_providers)
        if deletion == "during":
            remove_both()
        if provider == "google":
            return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": critique}]}}]})
        return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": critique}]})

    if scenario == "three_providers":
        _, generation = queue_generation(client, first)
        critics = reviews(app, client, second)
        operation_providers = {generation: "openai", critics["anthropic"]: "anthropic", critics["google"]: "google"}

        def anthropic(request):
            entered.append("anthropic")
            results.append(execute(app, critics["google"], "google", images("google", lambda request: deepest(request, "google"))))
            return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": critique}]})

        def openai(request):
            entered.append("openai")
            results.append(execute(app, critics["anthropic"], "anthropic", images("anthropic", anthropic)))
            return image_response()

        def images(provider, callback):
            from round_robin.providers.images import HTTPImageProvider
            return HTTPImageProvider(provider, configuration, api_key="synthetic", transport=httpx.MockTransport(callback))

        results.append(execute(app, generation, "openai", images("openai", openai)))
        assert entered == ["openai", "anthropic", "google"]
    else:
        first_critics, second_critics = reviews(app, client, first), reviews(app, client, second)
        operation_providers = {first_critics["anthropic"]: "anthropic", second_critics["anthropic"]: "anthropic"}

        def images(provider, callback):
            from round_robin.providers.images import HTTPImageProvider
            return HTTPImageProvider(provider, configuration, api_key="synthetic", transport=httpx.MockTransport(callback))

        def first_critic(request):
            entered.append("anthropic")
            results.append(execute(app, second_critics["anthropic"], "anthropic",
                                   images("anthropic", lambda request: deepest(request, "anthropic"))))
            return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": critique}]})

        results.append(execute(app, first_critics["anthropic"], "anthropic", images("anthropic", first_critic)))
        assert entered == ["anthropic", "anthropic"]
    if deletion == "after":
        remove_both()
    assert deletions == [True]
    saved = ledger_snapshot(factory, operation_providers)
    with factory() as session:
        ledger = [session.get(BudgetOperation, identity) for identity in operation_providers]
        exposure = operations_exposure(ledger)
        release = min(aware(row.authorized_at) for row in ledger) + timedelta(seconds=720)
        if deletion == "during":
            assert not provider_capacity_available(session, "anthropic", mandatory=True)
            if scenario == "two_anthropic":
                assert provider_capacity_available(session, "openai", mandatory=True)

    if resumed:
        with factory() as session:
            run = session.get(Run, run_id)
            version, corrected = run.version, {**run.input_snapshot, "horizon_months": 24}
        response = client.post(f"/api/runs/{run_id}/clarifications", json={
            "command_id": str(uuid4()), "expected_run_version": version, "brief": corrected,
        })
        assert response.status_code == 200, response.text
    else:
        run_id = start_text(client)

    def assert_queued():
        with factory() as session:
            run = session.get(Run, run_id)
            assert run.status == "queued" and run.stop_reason is None
            assert run.active_started_at is None and active_elapsed(run) == previous_active
            assert (run.first_admitted_at is not None) is resumed
            assert session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "proposal")) is None
            if not resumed:
                assert session.scalar(select(Step.id).where(Step.run_id == run_id)) is None

    if deletion == "during":
        advance(factory, run_id)
        assert_queued()
        with at(monkeypatch, release - timedelta(seconds=60)):
            advance(factory, run_id)
            assert_queued()
        with at(monkeypatch, release + timedelta(seconds=offset)):
            advance(factory, run_id)
            if offset < 0:
                assert_queued()
            else:
                drain(factory)
        if offset < 0:
            with at(monkeypatch, release):
                drain(factory)
    else:
        # A trustworthy return frees local capacity despite unknown money.
        drain(factory)

    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        proposals = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
        assert len(proposals) == 3 and all(step.status == "succeeded" and step.calls == 1 for step in proposals)
        intake = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")))
        assert len(intake) == 1 and intake[0].calls == 1
        assert operations_exposure([session.get(BudgetOperation, identity) for identity in operation_providers]) == exposure > 0
    assert ledger_snapshot(factory, operation_providers) == saved
    before = list(entered)
    for identity, provider in operation_providers.items():
        execute(app, identity, provider, images(provider, lambda request: pytest.fail("Deleted operation resent")))
    assert entered == before
