"""Committed receipts recover exact results or fail closed without new work."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import hashlib
import hmac
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.test_api import command, create, start
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Command, Draft, Event, Meeting, ReportVersion, Run, Step, utcnow
from round_robin.operations.maintenance import maintenance
from round_robin.schemas.discussion import ScopedAssessmentCommand


@pytest.fixture
def application(tmp_path):
    settings = replace(Settings(), development=True, hosted_enabled=False,
        execution_mode="simulated", paid_access_enabled=False, real_model_v0=False,
        artifact_directory=tmp_path / "artifacts",
        durability_control_directory=tmp_path / "control",
        command_hash_key="synthetic-receipt-regression-key-32-characters")
    app = create_app(f"sqlite:///{tmp_path / 'api.db'}", settings=settings, initialize=True)
    app.state.identity_provider = lambda request: request.headers.get("x-synthetic-owner", "owner_local")
    yield app
    app.state.engine.dispose()


@pytest.fixture
def client(application):
    with TestClient(application) as connection:
        yield connection


def _activity(application, run_id):
    """Observe work/publication effects independently of the receipt codec."""
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        return deepcopy({
            "run": (run.version, run.report_version, run.event_sequence, run.configuration),
            "events": [(row.id, row.sequence, row.event_type, row.payload)
                for row in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))],
            "reports": [(row.id, row.version, row.event_cutoff, row.content)
                for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)
                    .order_by(ReportVersion.version))],
            "calls": [tuple(row) for row in session.execute(select(Step.id, Step.calls).where(
                Step.run_id == run_id).order_by(Step.id))],
            "attempts": list(session.scalars(select(Attempt.id).where(Attempt.run_id == run_id).order_by(Attempt.id))),
            "commands": [tuple(row) for row in session.execute(select(Command.owner_id, Command.command_id).order_by(
                Command.owner_id, Command.command_id))],
        })


def _exact_result(client, run_id, body, expected):
    replay = client.post(f"/api/runs/{run_id}/assessments", json=body)
    assert replay.status_code == 201 and replay.json() == expected, replay.text
    lookup = client.get(f"/api/commands/{body['command_id']}")
    assert lookup.status_code == 200, lookup.text
    assert lookup.json()["outcome"] == "committed" and lookup.json()["status_code"] == 201
    assert lookup.json()["result"] == expected
    abandoned = client.post(f"/api/commands/{body['command_id']}/abandon")
    assert abandoned.status_code == 200, abandoned.text
    assert abandoned.json()["status"] == "committed" and abandoned.json()["result"] == expected


def _unavailable_result(client, endpoint, body, private_text):
    replay = client.post(endpoint, json=body)
    assert replay.status_code == 409, replay.text
    error = replay.json()["error"]
    assert error["code"] == "committed_receipt_unavailable" and error["command_outcome"] == "committed"
    assert error["retry_scope"] == "none"
    lookup = client.get(f"/api/commands/{body['command_id']}")
    assert lookup.status_code == 200 and lookup.json()["outcome"] == "committed", lookup.text
    assert lookup.json()["result"].get("receipt_unavailable") is True
    abandoned = client.post(f"/api/commands/{body['command_id']}/abandon")
    assert abandoned.status_code == 200 and abandoned.json()["status"] == "committed", abandoned.text
    assert abandoned.json()["result"].get("receipt_unavailable") is True
    assert all(private_text not in response.text for response in (replay, lookup, abandoned))
    return lookup.json()["result"]


def _saved_assessment(client, application):
    brief = complete_brief().model_dump(mode="json")
    brief["deadline"] = None
    meeting = create(client, brief)
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    drain(application.state.session_factory)
    endpoint = f"/api/runs/{run_id}/assessments"
    page = client.get(endpoint)
    assert page.status_code == 200, page.text
    target = next(item for item in page.json()["targets"] if item["target_type"] == "requirement")
    first_body, first_result = None, None
    version = page.json()["run_version"]
    for index in range(2):
        # A long first note makes retaining that full legacy response observable.
        note = f"Synthetic immutable observation {index}: " + "x" * 1600
        body = command(expected_run_version=version, result="unknown", attestation=note,
            **{key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")})
        saved = client.post(endpoint, json=body)
        assert saved.status_code == 201, saved.text
        version = saved.json()["run_version"]
        if first_body is None:
            first_body, first_result = body, saved.json()
    # Replaying the earlier command must retain its earlier historical selection.
    before = _activity(application, run_id)
    _exact_result(client, run_id, first_body, first_result)
    assert _activity(application, run_id) == before
    return run_id, first_body, first_result


def _install_legacy_receipt(application, run_id, body, result):
    """Reproduce the pre-reference command protocol, including schema defaults.

    Historical API handlers hashed model_dump(mode="json"), so UUIDs, optional
    valid_until and requirement_id must be represented exactly as they were then.
    This deliberately does not use the new production command hash helper.
    """
    typed = ScopedAssessmentCommand.model_validate(body).model_dump(mode="json")
    encoded = json.dumps({"kind": "attest_inputs", "body": {"run_id": run_id, **typed}},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    old_hash = hmac.new(application.state.settings.command_hash_key.encode(), encoded, hashlib.sha256).hexdigest()
    with application.state.session_factory.begin() as session:
        row = session.get(Command, (result["items"][-1]["actor_id"], body["command_id"]))
        row.result, row.body_hash = deepcopy(result), old_hash


@pytest.mark.parametrize("damage", ["targets", "run_version", "history", "report", "report_time"])
def test_damaged_assessment_reference_never_reexecutes_or_publishes(client, application, damage):
    run_id, body, result = _saved_assessment(client, application)
    actor = result["items"][-1]["actor_id"]
    with application.state.session_factory.begin() as session:
        row = session.get(Command, (actor, body["command_id"]))
        if damage in {"targets", "run_version"}:
            altered = deepcopy(row.result)
            if damage == "targets":
                altered["targets"][0]["label"] = "Synthetic altered historical target"
            else:
                altered["run_version"] += 1
            row.result = altered
        elif damage == "history":
            event = session.scalar(select(Event).where(Event.run_id == run_id,
                Event.event_type == "evidence.attestation_recorded").order_by(Event.sequence).limit(1))
            altered = deepcopy(event.payload)
            altered["assessment"]["attestation"] = "Synthetic altered saved owner observation"
            event.payload = altered
        else:
            report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id,
                ReportVersion.version == result["report_version"]))
            if damage == "report":
                report.content = {**report.content, "next_action": "Synthetic changed historical report instruction"}
            else:
                report.created_at += timedelta(microseconds=1)
    before = _activity(application, run_id)
    _unavailable_result(client, f"/api/runs/{run_id}/assessments", body, body["attestation"])
    assert _activity(application, run_id) == before


@pytest.mark.parametrize("legacy", [False, True], ids=["signed-reference", "legacy-full"])
def test_copied_assessment_receipt_cannot_disclose_another_owners_result(client, application, legacy):
    run_id, body, result = _saved_assessment(client, application)
    if legacy:
        _install_legacy_receipt(application, run_id, body, result)
        _exact_result(client, run_id, body, result)
    client.headers["x-synthetic-owner"] = "owner_other"
    create(client)
    assert client.get(f"/api/commands/{body['command_id']}").status_code == 404
    # A faulty restore copies the receipt into the other owner's command scope.
    with application.state.session_factory.begin() as session:
        source = session.get(Command, (result["items"][-1]["actor_id"], body["command_id"]))
        session.add(Command(owner_id="owner_other", command_id=source.command_id,
            command_type=source.command_type, body_hash=source.body_hash, resource_id=source.resource_id,
            meeting_id=source.meeting_id, result=deepcopy(source.result), status_code=source.status_code))
    before = _activity(application, run_id)
    _unavailable_result(client, f"/api/runs/{run_id}/assessments", body, body["attestation"])
    assert _activity(application, run_id) == before
    del client.headers["x-synthetic-owner"]
    _exact_result(client, run_id, body, result)


@pytest.mark.parametrize("convertible", [True, False], ids=["lossless-conversion", "unsupported-retained"])
def test_authentic_legacy_receipts_remain_readable_through_best_effort_conversion(client, application, convertible):
    run_id, body, result = _saved_assessment(client, application)
    _install_legacy_receipt(application, run_id, body, result)
    if not convertible:
        # Historical writers sometimes used separate clocks for the assessment
        # and report. A full receipt remains readable when an exact reference
        # cannot represent that report timestamp.
        with application.state.session_factory.begin() as session:
            report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id,
                ReportVersion.version == result["report_version"]))
            report.created_at += timedelta(microseconds=1)
    _exact_result(client, run_id, body, result)
    before = _activity(application, run_id)
    maintenance(application.state.session_factory, application.state.settings.artifact_directory, now=utcnow())
    _exact_result(client, run_id, body, result)
    assert _activity(application, run_id) == before
    with application.state.session_factory() as session:
        row = session.get(Command, (result["items"][-1]["actor_id"], body["command_id"]))
        stored = deepcopy(row.result)
    if convertible:
        assert stored != result and body["attestation"] not in json.dumps(stored)
    else:
        assert stored == result


def test_new_assessment_receipt_cannot_be_downgraded_to_a_valid_looking_legacy_body(client, application):
    run_id, body, result = _saved_assessment(client, application)
    with application.state.session_factory.begin() as session:
        row = session.get(Command, (result["items"][-1]["actor_id"], body["command_id"]))
        # Keep the authentic new request binding while replacing only its saved
        # result with the exact page the legacy API would have stored.
        row.result = deepcopy(result)
    before = _activity(application, run_id)
    _unavailable_result(client, f"/api/runs/{run_id}/assessments", body, body["attestation"])
    assert _activity(application, run_id) == before


def test_expired_generic_receipt_keeps_command_conflicts_and_never_creates_again(client, application):
    body = command(brief=complete_brief().model_dump(mode="json"))
    created = client.post("/api/meetings", json=body)
    assert created.status_code == 201, created.text
    with application.state.session_factory.begin() as session:
        row = session.get(Command, ("owner_local", body["command_id"]))
        row.created_at = utcnow() - timedelta(days=31)
    maintenance(application.state.session_factory, application.state.settings.artifact_directory, now=utcnow())
    expired = _unavailable_result(client, "/api/meetings", body, body["brief"]["title"])
    assert expired.get("receipt_expired") is True
    changed = {**body, "brief": {**body["brief"], "title": "Synthetic different meeting request"}}
    conflict = client.post("/api/meetings", json=changed)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "command_conflict", conflict.text
    with application.state.session_factory() as session:
        meetings = list(session.scalars(select(Meeting)))
        assert len(meetings) == 1 and meetings[0].id == created.json()["id"]
        draft = session.get(Draft, meetings[0].id)
        assert draft.revision == 1 and draft.payload == created.json()["draft"]
        assert list(session.scalars(select(Run.id))) == []
        stored = session.get(Command, ("owner_local", body["command_id"]))
        assert not stored.gone and body["brief"]["title"] not in json.dumps(stored.result)
