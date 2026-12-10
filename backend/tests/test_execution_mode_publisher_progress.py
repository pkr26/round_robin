"""Paused live intentions must not starve permitted outbox deliveries."""
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
import round_robin.orchestration.configuration as configuration_module
from fastapi.testclient import TestClient
from round_robin.database.models import Outbox, Run, utcnow
from round_robin.database.services import enqueue
from round_robin.dispatcher.service import dispatch_once
from round_robin.fixtures import sample_brief
from sqlalchemy import select

from backend.tests.test_runtime_regressions import live_app, start_live


def command(**values):
    return {"command_id": str(uuid4()), **values}


@pytest.mark.parametrize("neighbor", ["simulated_advance", "finalize"])
def test_paused_live_head_does_not_starve_permitted_neighbor(tmp_path, monkeypatch, neighbor):
    app, _configuration = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    try:
        with TestClient(app) as client:
            _meeting_id, blocked_id = start_live(client)
            if neighbor == "simulated_advance":
                created = client.post("/api/meetings", json=command(brief=sample_brief().model_dump(mode="json")))
                assert created.status_code == 201
                meeting = created.json()
                quote = client.post(f"/api/meetings/{meeting['id']}/preflight",
                                    json=command(expected_draft_revision=1, mode="simulated"))
                assert quote.status_code == 200 and quote.json()["blockers"] == []
                started = client.post(f"/api/meetings/{meeting['id']}/runs",
                                      json=command(expected_draft_revision=1, preflight_id=quote.json()["id"]))
                assert started.status_code == 202
                neighbor_id = started.json()["id"]
            else:
                _meeting_id, neighbor_id = start_live(client)
                with factory.begin() as session:
                    run = session.get(Run, neighbor_id)
                    run.status = "cancel_requested"
                    enqueue(session, run, "finalize")
        with factory.begin() as session:
            blocked = session.scalar(select(Outbox).where(Outbox.run_id == blocked_id, Outbox.kind == "advance"))
            blocked.due_at = utcnow() - timedelta(minutes=1)
            blocked_identity = blocked.id
        monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode="simulated"))
        sent = []
        for _ in range(4):
            dispatch_once(session_factory=factory, sender=lambda *item: sent.append(item), limit=1)
        # These are delivery and progress assertions, not private call counts.
        assert not any(kind == "advance" and argument == blocked_id for kind, argument in sent)
        if neighbor == "simulated_advance":
            assert any(kind == "advance" and argument == neighbor_id for kind, argument in sent)
        else:
            assert any(kind == "finalize" for kind, _argument in sent)
        with factory() as session:
            blocked = session.get(Outbox, blocked_identity)
            assert blocked.status == "pending" and blocked.publication_attempts == 0 and blocked.published_at is None
    finally:
        app.state.engine.dispose()
