"""Exercise saved-history boundaries through the offline application."""

from dataclasses import replace
import json

from alembic import command as alembic
from fastapi.testclient import TestClient
from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import String, cast, select

from backend.tests.test_api import application, client, create, start
from backend.tests.test_audit_saved_report_behavior import _download, _export, _publish
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.database.services import append_event
from round_robin.operations.recovery import alembic_config
from round_robin.reports import insights, readiness
from round_robin.research import discussion


SYNTHETIC_KEY = "offline-saved-contribution-history-boundary-fixture"
HISTORICAL_STEP = "step_history_boundary_archived"
UNVERIFIED_STEP = "step_history_boundary_unverified"


def _contribution(run_id, step_id, slot):
    return Step(
        id=step_id, run_id=run_id, stage="proposal", status="succeeded",
        role_slot_id=slot, provider="openai",
        result_json={"output": {"summary": "An offline fixture contribution."}},
    )


def _commit_payload(step_id):
    return {"step_id": step_id, "stage": "proposal", "provider": "openai", "simulated": True}


def _seed_unverified_history(application, run_id, sequences):
    """Represent a partial import with an unvalidated contribution and receipts."""
    with application.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        session.add(_contribution(run_id, UNVERIFIED_STEP, "history_boundary_import"))
        session.add_all(
            Event(
                id=f"event_history_boundary_import_{index}_{run_id}", run_id=run_id,
                sequence=sequence, event_type="content.committed", payload=_commit_payload(UNVERIFIED_STEP),
            )
            for index, sequence in enumerate(sequences)
        )
        run.event_sequence = max(run.event_sequence, *sequences)


def _stored_history(application, run_id):
    with application.state.session_factory() as session:
        steps = session.execute(
            select(Step.id, Step.status, cast(Step.result_json, String))
            .where(Step.run_id == run_id, Step.result_json.is_not(None))
            .order_by(Step.id)
        ).all()
        events = session.execute(
            select(Event.id, Event.sequence, Event.event_type, cast(Event.payload, String))
            .where(Event.run_id == run_id)
            .order_by(Event.sequence)
        ).all()
    return dict((row[0], tuple(row[1:])) for row in [*steps, *events])


def _assert_history_rejected(response):
    assert response.status_code == 503, "The saved message reader accepted an invalid history"
    error = response.json()
    assert error["error"]["code"] == "saved_result_unavailable"
    assert "items" not in error


def test_new_contribution_history_rejects_nonpositive_commit_sequence(client, application):
    run_id, _ = _publish(client, application)
    path = f"/api/runs/{run_id}/messages"
    healthy = client.get(path)
    assert healthy.status_code == 200 and healthy.json()["items"]
    with application.state.session_factory() as session:
        assert session.get(Run, run_id).integrity_start_sequence == 1

    _seed_unverified_history(application, run_id, (0,))

    _assert_history_rejected(client.get(path))


def test_published_report_reads_and_exports_without_current_policy_helpers(client, application, monkeypatch):
    run_id, report = _publish(client, application)
    stored = select(cast(ReportVersion.content, String)).where(ReportVersion.id == report["id"])
    with application.state.session_factory() as session:
        original_bytes = session.scalar(stored)
    assert json.loads(original_bytes) == report

    def reject(*args, **kwargs):
        raise ValueError("Synthetic publication rule change")

    monkeypatch.setattr(readiness, "derive_readiness", reject)
    monkeypatch.setattr(insights, "cost_comparison", reject)
    monkeypatch.setattr(discussion, "_openings", reject)
    for suffix in ("report", f"reports/{report['version']}", "snapshot"):
        response = client.get(f"/api/runs/{run_id}/{suffix}")
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["report"] if suffix == "snapshot" else body) == report
    assert _download(client, _export(client, run_id, report, "json")).json() == report
    with application.state.session_factory() as session:
        assert session.scalar(stored) == original_bytes


def _migration_fixture(initial, url, length):
    with TestClient(initial) as connection:
        accepted = start(connection, create(connection))
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
    with initial.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        session.add(_contribution(run_id, HISTORICAL_STEP, "history_boundary_archive"))
        first = append_event(session, run, "content.committed", _commit_payload(HISTORICAL_STEP))
        assert first.sequence < length - 2
        # The retained archive has a gap before the last historical event.
        run.event_sequence = length - 1
        last = append_event(session, run, "history.fixture_retained", {})
        assert last.sequence == length
    old = _stored_history(initial, run_id)
    initial.state.engine.dispose()
    config = alembic_config(url)
    alembic.stamp(config, "head")
    alembic.downgrade(config, "e7209a4f361c")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", SYNTHETIC_KEY)
        alembic.upgrade(config, "head")
    upgraded = create_app(url, settings=initial.state.settings)
    return upgraded, run_id, old


@pytest.mark.parametrize("origin", ("new", "migrated"))
@settings(max_examples=8, derandomize=True, deadline=None)
@given(length=st.integers(min_value=6, max_value=12), position=st.sampled_from(("before", "nonpositive", "current", "repeated")))
@example(length=6, position="before")
@example(length=8, position="repeated")
def test_saved_contribution_history_boundary_property(tmp_path_factory, origin, length, position):
    private = tmp_path_factory.mktemp("history-boundary")
    url = f"sqlite:///{private / 'history.db'}"
    settings = replace(Settings(), artifact_directory=private / "artifacts", command_hash_key=SYNTHETIC_KEY)
    initial = create_app(url, settings=settings, initialize=True)
    app = initial
    try:
        if origin == "migrated":
            app, run_id, old = _migration_fixture(initial, url, length)
            assert old[HISTORICAL_STEP][0] == "succeeded"
        else:
            with TestClient(initial) as connection:
                run_id, _ = _publish(connection, initial)
            old = _stored_history(initial, run_id)

        with TestClient(app) as connection:
            path = f"/api/runs/{run_id}/messages"
            control = connection.get(path)
            assert control.status_code == 200, control.text
            recognized = {row["id"]: row["contribution"] for row in control.json()["items"]}
            assert recognized
            if origin == "migrated":
                assert recognized == {HISTORICAL_STEP: json.loads(old[HISTORICAL_STEP][1])}
            assert _stored_history(app, run_id) == old

            with app.state.session_factory() as session:
                run = session.get(Run, run_id)
                boundary = run.integrity_start_sequence
                current_sequence = run.event_sequence
                assert boundary == (length + 1 if origin == "migrated" else 1)
            positions = {
                "before": (boundary - 2 if boundary > 1 else 0,),
                "nonpositive": (-length,),
                "current": (current_sequence + 1,),
                "repeated": (boundary - 3, boundary - 2) if boundary > 1 else (current_sequence + 1, current_sequence + 2),
            }
            _seed_unverified_history(app, run_id, positions[position])
            _assert_history_rejected(connection.get(path))
            after = _stored_history(app, run_id)
            assert {identity: after[identity] for identity in old} == old
    finally:
        app.state.engine.dispose()
        if app is not initial:
            initial.state.engine.dispose()
