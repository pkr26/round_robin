"""Offline runtime regressions carried forward from the November 17 audit."""

from dataclasses import replace
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_image_worker import FakeImageAdapter, image_configuration, seed_image
from backend.tests.test_orchestration import drain, elapse_retry_wait, factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Run, Step
from round_robin.database.services import lock_policies
from round_robin.database.visual_models import DesignOperation
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.image_tasks import execute_image_operation
from round_robin.worker.tasks import build_request, execute_step


def _start_intake(factory, run_id):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        return session.execute(
            select(Step.id).where(Step.run_id == run_id, Step.stage == "intake")
        ).scalar_one()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-RUNTIME-01")
def test_session_runtime_01(factory, image_configuration, tmp_path):
    run_id = seed(factory)
    intake_id = _start_intake(factory, run_id)
    text = {vendor: SimulatedProvider(vendor) for vendor in ("openai", "anthropic", "google")}
    assert execute_step(intake_id, session_factory=factory, adapter_registry=text)["status"] == "persisted"
    with factory() as session:
        proposal_ids = session.scalars(
            select(Step.id).where(Step.run_id == run_id, Step.stage == "proposal")
        ).all()
    assert len(proposal_ids) == 3
    for step_id in proposal_ids:
        assert execute_step(step_id, session_factory=factory, adapter_registry=text)["status"] == "persisted"
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).stage) == ("running", "synthesis")

    _, image_id = seed_image(factory, image_configuration)
    image = FakeImageAdapter("openai", image_configuration, factory)
    image_call = {
        "session_factory": factory,
        "provider_registry": {"openai": image},
        "artifact_directory": tmp_path / "image-artifacts",
    }
    first_result = execute_image_operation(image_id, **image_call)
    first_calls = image.calls
    with factory() as session:
        first_status = session.get(DesignOperation, image_id).payload["status"]
        first_reserved = session.get(BudgetOperation, image_id) is not None

    drain(factory, text)
    with factory() as session:
        assert session.get(Run, run_id).status == "completed"
    execute_image_operation(image_id, **image_call)
    assert image.calls == 1, "The synthetic image should be sent once once the text run can finish"

    if first_result["status"] != "capacity_wait" or first_status != "queued" or first_calls or first_reserved:
        raise AuditBehaviorFailure(
            "SESSION-RUNTIME-01",
            "Optional image generation must wait without authorizing or sending while text synthesis is ready. "
            f"Worker returned {first_result['status']}, operation was {first_status}, "
            f"adapter calls were {first_calls}, and a reservation existed: {first_reserved}."
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-RUNTIME-02")
def test_session_runtime_02(factory, tmp_path):
    config_path = tmp_path / "synthetic-provider-config.json"
    config_path.write_text(json.dumps(synthetic_configuration()))
    settings = replace(
        Settings(), provider_config_file=config_path, paid_access_enabled=True,
        artifact_directory=tmp_path / "artifacts",
    )
    app = create_app(f"sqlite:///{tmp_path / 'preflight.sqlite'}", settings=settings, initialize=True)
    brief = DraftBrief.model_validate({
        **sample_brief().model_dump(mode="json"),
        "background": "x" * 12000,
        "goal": "g" * 4000,
        "question": "q" * 4000,
    })
    with TestClient(app) as client:
        with app.state.session_factory.begin() as session:
            for policy in lock_policies(session, "owner_local"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief.model_dump(mode="json")})
        assert meeting.status_code == 201, meeting.text
        quote = client.post(f"/api/meetings/{meeting.json()['id']}/preflight", json={
            "command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live",
        })
        assert quote.status_code == 200, quote.text
    preflight = quote.json()
    assert preflight["paid_access_enabled"], "The synthetic quote must be funded"

    # Construct the normal intake packet independently of live Start so the
    # same request can be checked even when preflight correctly blocks Start.
    run_id = seed(factory, brief=brief)
    step_id = _start_intake(factory, run_id)
    with factory() as session:
        request = build_request(session, session.get(Run, run_id), session.get(Step, step_id))
    adapter = HTTPProvider("openai", preflight["configuration"], api_key="synthetic")
    try:
        adapter.conservative_bound(request)
    except ProviderFailure as failure:
        assert failure.code == "context_limit" and not failure.may_have_sent
        if not any("context" in blocker.lower() for blocker in preflight["blockers"]):
            raise AuditBehaviorFailure("SESSION-RUNTIME-02", "Live preflight must report the configured context limit before Start.")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-RUNTIME-03")
def test_session_runtime_03(factory):
    run_id = seed(factory)
    step_id = _start_intake(factory, run_id)
    evaluated = []

    class UnconfiguredProvider(SimulatedProvider):
        def conservative_bound(self, request):
            evaluated.append(self.provider)
            raise ProviderFailure("provider_configuration_invalid", may_have_sent=False)

    adapters = {
        "openai": UnconfiguredProvider("openai"),
        "anthropic": UnconfiguredProvider("anthropic"),
        "google": SimulatedProvider("google"),
    }
    for _ in range(3):
        elapse_retry_wait(factory, step_id)
        execute_step(step_id, session_factory=factory, adapter_registry=adapters)

    assert evaluated[:2] == ["openai", "anthropic"], "Both invalid adapters must be evaluated to exercise fallback"
    with factory() as session:
        authorized = session.scalars(select(Attempt.provider).where(Attempt.step_id == step_id)).all()
    assert set(authorized).isdisjoint({"openai", "anthropic"})

    if len(evaluated) != len(set(evaluated)):
        raise AuditBehaviorFailure("SESSION-RUNTIME-03", f"Pre-send fallback must not revisit a rejected configuration: {evaluated}")
