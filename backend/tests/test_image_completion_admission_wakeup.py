"""Image executor returns wake queued text admission while preserving capacity."""

from copy import deepcopy
from datetime import timedelta
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_visual import upload_original, visual_app
from backend.tests.test_visual_review_regressions import (
    configure,
    create,
    execute,
    prepare,
)
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation
from round_robin.fixtures import sample_brief
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import active_elapsed, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.images import HTTPImageProvider
from round_robin.providers.simulated import SimulatedProvider


def _money(factory, identity):
    with factory() as session:
        row = session.get(BudgetOperation, identity)
        return deepcopy(
            {column.name: getattr(row, column.name) for column in row.__table__.columns}
        )


def _queue_anthropic_review(app, client, meeting):
    design = upload_original(
        client, create(client, meeting, mode="review_only", maximum="0.20")
    )
    quote = prepare(client, design, "review")
    assert quote["blockers"] == []
    response = client.post(
        f"/api/design-sessions/{design['id']}/reviews",
        json={
            "command_id": str(uuid4()),
            "expected_revision": design["revision"],
            "preflight_id": quote["id"],
        },
    )
    assert response.status_code == 202, response.text
    with app.state.session_factory() as session:
        return next(
            row.id
            for row in session.scalars(
                select(DesignOperation).where(
                    DesignOperation.session_id == design["id"]
                )
            )
            if row.provider == "anthropic"
        )


@pytest.mark.parametrize("inner_outcome", ["success", "timeout"])
@pytest.mark.parametrize("delete_outer", [False, True])
def test_one_return_wakes_same_text_ticket_while_other_image_is_still_inflight(
    visual_app, monkeypatch, tmp_path, inner_outcome, delete_outer
):
    """A single trustworthy return must release a saturated provider immediately.

    No time jump is used. The remaining image call is still inside its real HTTP
    adapter; success and unknown-billed failure both count as executor returns.
    The completed operation's optional payload is damaged before text execution.
    """
    app, client, first, _ = visual_app
    sessions = app.state.session_factory
    configuration = configure(app, monkeypatch, tmp_path)
    response = client.post(
        "/api/meetings",
        json={
            "command_id": str(uuid4()),
            "brief": sample_brief().model_dump(mode="json"),
        },
    )
    assert response.status_code == 201, response.text
    outer = _queue_anthropic_review(app, client, first)
    inner = _queue_anthropic_review(app, client, response.json())
    queued = []
    observed = []
    critique = json.dumps({"findings": [], "limitations": []})

    def reply():
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": critique}],
            },
        )

    def inner_request(request):
        run_id = seed(sessions, suffix="independent_partial_return")
        queued.append(run_id)
        with sessions.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        with sessions() as session:
            run = session.get(Run, run_id)
            assert run.status == "queued" and run.first_admitted_at is None
            assert run.active_started_at is None and active_elapsed(run) == 0
            assert (
                session.scalar(select(Attempt.id).where(Attempt.run_id == run_id))
                is None
            )
            assert session.scalar(select(Step.id).where(Step.run_id == run_id)) is None
            assert (
                admission.external_executor_providers(session).count("anthropic") == 2
            )
        if inner_outcome == "timeout":
            raise ProviderFailure("timeout")
        return reply()

    class ObserveText(SimulatedProvider):
        def generate(self, request):
            with sessions() as session:
                # Every text request really entered while outer was still sent.
                external = admission.external_executor_providers(session)
                assert external == ["anthropic"]
                pending = list(
                    session.scalars(
                        select(Attempt).where(
                            Attempt.status == "authorized",
                            Attempt.completed_at.is_(None),
                        )
                    )
                )
                assert len(pending) + len(external) <= 3
                for provider in ("openai", "anthropic", "google"):
                    assert (
                        sum(item.provider == provider for item in pending)
                        + external.count(provider)
                        <= 2
                    )
                observed.append(request.run_id)
            return super().generate(request)

    def outer_request(request):
        adapter = HTTPImageProvider(
            "anthropic",
            configuration,
            api_key="synthetic",
            transport=httpx.MockTransport(inner_request),
        )
        assert execute(app, inner, "anthropic", adapter) == {"status": "persisted"}
        with sessions() as session:
            completed = session.get(BudgetOperation, inner)
            assert completed.status == "unknown" and completed.settled_usd is None
            assert completed.metadata_json["executor_capacity"] == {
                "completed": True,
            }
            assert operations_exposure([completed]) > 0
            assert admission.external_executor_providers(session) == ["anthropic"]
        before = {identity: _money(sessions, identity) for identity in (outer, inner)}
        # A completion receipt remains authoritative when optional payloads fail.
        with sessions.begin() as session:
            session.execute(
                text(
                    "UPDATE design_operations SET payload=:payload WHERE id=:identity"
                ),
                {"payload": json.dumps("independent-opaque"), "identity": inner},
            )
        if delete_outer:
            response = client.request(
                "DELETE",
                f"/api/meetings/{first['id']}",
                json={"command_id": str(uuid4())},
            )
            assert response.status_code == 200, response.text
        registry = {
            provider: ObserveText(provider)
            for provider in ("openai", "anthropic", "google")
        }
        drain(sessions, registry=registry)
        with sessions() as session:
            run = session.get(Run, queued[0])
            assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
            proposals = list(
                session.scalars(
                    select(Step).where(Step.run_id == run.id, Step.stage == "proposal")
                )
            )
            assert len(proposals) == 3 and all(
                row.status == "succeeded" and row.calls == 1 for row in proposals
            )
            assert admission.external_executor_providers(session) == ["anthropic"]
        assert {
            identity: _money(sessions, identity) for identity in (outer, inner)
        } == before
        return reply()

    adapter = HTTPImageProvider(
        "anthropic",
        configuration,
        api_key="synthetic",
        transport=httpx.MockTransport(outer_request),
    )
    result = execute(app, outer, "anthropic", adapter)
    assert result == {
        "status": "persistence_unconfirmed" if delete_outer else "persisted"
    }
    assert observed and set(observed) == set(queued)
    # Neither the opaque completed operation nor the surviving/tombstoned one
    # may resend.
    for identity in (inner, outer):
        replay = HTTPImageProvider(
            "anthropic",
            configuration,
            api_key="synthetic",
            transport=httpx.MockTransport(lambda request: pytest.fail("image resent")),
        )
        execute(app, identity, "anthropic", replay)


@pytest.mark.parametrize("bad_completed", [1, "true", [True], {"value": True}])
def test_truthy_completion_metadata_does_not_release_paid_executor(
    factory, monkeypatch, bad_completed
):
    """Only literal JSON true can prove return; no truthiness coercion."""
    now = utcnow()
    seed(factory, suffix="independent_completion_control")
    with factory.begin() as session:
        for index in range(2):
            session.add(
                BudgetOperation(
                    id=f"independent_bad_completion_{index}",
                    run_id="independent_design",
                    owner_id="owner_test",
                    kind="visual_vision",
                    status="unknown",
                    reserved_usd="0.10",
                    authorized_at=now,
                    metadata_json={
                        "model_call": True,
                        "provider": "anthropic",
                        "session_id": "independent_design",
                        "fence": 0,
                        "epoch": 1,
                        "executor_capacity": {"completed": bad_completed},
                    },
                )
            )
    monkeypatch.setattr(admission, "utcnow", lambda: now + timedelta(seconds=719))
    with factory() as session:
        assert admission.external_executor_providers(session) == [
            "anthropic",
            "anthropic",
        ]
        assert not admission.provider_capacity_available(
            session, "anthropic", mandatory=True
        )
        assert admission.capacity_delay_seconds(session) == 0
    monkeypatch.setattr(admission, "utcnow", lambda: now + timedelta(seconds=720))
    with factory() as session:
        assert admission.external_executor_providers(session) == []
        assert admission.provider_capacity_available(
            session, "anthropic", mandatory=True
        )
        assert operations_exposure(list(session.scalars(select(BudgetOperation)))) > 0
