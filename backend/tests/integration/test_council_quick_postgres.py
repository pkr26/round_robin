"""Council-Quick on PostgreSQL 17 (rd-7-quick-executor), in a disposable schema of the explicit loopback test profile: a
council-v1 meeting started through the real preflight and Start routes, run by the real worker, T3 advance and publication
with scripted seats and a scripted clerk beside a legacy meeting, its file, its rows and its sealed decision read back; a
clerk refused once and asked again; a seat failing; an exception in decide() stopping only its own run; and two attestations
sent at once."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select, text

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import answers, brief, command, copied, drain, frame_and_pack, registry, scripts, start, steps
from backend.tests.hang_guard import HANG_GUARD_SECONDS
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.council_models import CouncilCell, CouncilDecision, CouncilPosition, CouncilQuote, CouncilSeat
from round_robin.database.models import Base, ReportVersion, Run, Step
from round_robin.database.safety import require_disposable_postgres
from round_robin.deliberation.simulator import ScriptedSeat
from round_robin.orchestration import council
from round_robin.orchestration.council_store import CouncilRunState
from round_robin.providers.scripted_council import CLERK
from round_robin.reports import integrity


@pytest.fixture
def app(tmp_path):
    value = os.environ.get("ROUND_ROBIN_TEST_DATABASE_URL")
    if not value or os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1":
        pytest.skip("Council-Quick on PostgreSQL requires the explicit disposable PostgreSQL profile")
    url = require_disposable_postgres(value)
    schema = "rr_council_quick_" + uuid4().hex
    administration = create_engine(url)
    with administration.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    made = create_app(url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False),
                      settings=replace(Settings(), artifact_directory=tmp_path / "artifacts", council=True))
    Base.metadata.create_all(made.state.engine)
    try:
        yield made
    finally:
        made.state.engine.dispose()
        with administration.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        administration.dispose()


@pins("decide-store", "publish-store", "record-frame", "stored-rows")
def test_a_council_meeting_given_a_file_beside_a_legacy_one_publishes_a_sealed_decision_on_postgresql(app):
    factory = app.state.session_factory
    terms = "The supplier bills the labels each month.\n\nReturned rolls are credited within ten working days."
    with TestClient(app) as client:
        legacy = start(client, council=False)
        run = start(client, files=[("supplier-terms.txt", terms)])
        drain(factory, registry(scripts("BBA")))
        content = client.get(f"/api/runs/{run['id']}/decision").json()
        assert client.get(f"/api/runs/{legacy['id']}/report").json()["execution_status"] == "completed"
        board = client.get(f"/api/runs/{run['id']}/board").json()
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("completed", "protocol_complete")
        counts = {model.__tablename__: session.scalar(select(func.count()).select_from(model).where(model.run_id == run["id"]))
                  for model in (CouncilSeat, CouncilCell, CouncilPosition, CouncilQuote, CouncilDecision)}
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"]))
        integrity.verify_report_version(session, row)
        integrity.verify_committed(session, row.run_id, row.event_cutoff)
        decision = session.get(CouncilDecision, (run["id"], 1))
        state = CouncilRunState.load(session, saved)
        stored = council.stored_record(session, state)
    assert counts == {"seats": 3, "cells": 45, "positions": 12, "quotes": counts["quotes"], "decisions": 1} and counts["quotes"] > 0
    clerk = steps(factory, run["id"])[CLERK]
    assert (content["minutes"]["template"], content["minutes"]["clerk"]["step_id"], content["minutes"]["record_sha256"]) == (False, clerk.id, decision.record_sha256)
    assert content["kind"] == council.KIND and content["decision"]["status"] == "majority" and content["decision"]["recommended"] == "O2"
    assert board["board_sha256"] == board["decision_board_sha256"] == decision.board_sha256
    assert stored.record_sha256 == decision.record_sha256 == content["record_sha256"]
    assert [item.text for item in state.pack.items if item.origin == "upload"] == [terms]


@pins("minutes-action")
def test_a_clerk_refused_once_is_asked_again_on_postgresql(app):
    def clerk(request) -> str:
        answer = json.loads(copied(request))
        if "YOUR FIRST ANSWER WAS REFUSED" not in request.packet()["task"]:
            answer["headline"]["status"] = "consensus"
        return json.dumps(answer)

    factory = app.state.session_factory
    frame, pack = frame_and_pack()
    openings = {letter: ScriptedSeat(letter, script, 0).opening(frame, pack) for letter, script in scripts("BBA").items()}
    with TestClient(app) as client:
        run = start(client)
        drain(factory, answers({**openings, CLERK: clerk}))
        content = client.get(f"/api/runs/{run['id']}/decision").json()
    with factory() as session:
        rounds = list(session.execute(select(Step.round, Step.status, Step.error_code).where(Step.run_id == run["id"], Step.stage == "minutes").order_by(Step.round)))
        assert (session.get(Run, run["id"]).status, [tuple(row) for row in rounds]) == ("completed", [(1, "failed", "answer_not_kept"), (2, "succeeded", None)])
    assert content["minutes"]["template"] is False and content["minutes"]["headline"].startswith("Majority 2-1 for O2")


@pins("publish-limited")
def test_a_seat_failing_and_an_exception_in_decide_on_postgresql(app, monkeypatch):
    factory = app.state.session_factory
    real = council.decide

    def failing(frame, board, **dates):
        if frame.question.startswith("Which label system should the broken"):
            raise RuntimeError("decide() raised")
        return real(frame, board, **dates)

    monkeypatch.setattr(council, "decide", failing)
    with TestClient(app) as client:
        broken = start(client, brief(question="Which label system should the broken meeting choose?"))
        healthy = start(client)
        drain(factory, registry(scripts("BBA"), faults={"C": "refusal"}))
    with factory() as session:
        stopped, done = session.get(Run, broken["id"]), session.get(Run, healthy["id"])
        assert (stopped.status, stopped.stop_reason) == ("failed", "report_publication_blocked")
        assert (done.status, done.stop_reason) == ("completed_with_limitations", "openings_incomplete")
    assert steps(factory, broken["id"])["A"].result_json["contribution"]


def test_of_two_attestations_sent_at_once_one_is_taken_and_the_other_told_of_the_new_version_on_postgresql(app):
    """The owner gives opposite verdicts on one cell from two windows, each on the version of the run it shows (docs/adr/0031)."""
    factory = app.state.session_factory
    with TestClient(app) as client:
        path = f"/api/runs/{start(client)['id']}"
        drain(factory, registry(scripts("BBA")))
        page = client.get(f"{path}/assessments").json()
    target = next(item for item in page["targets"] if (item["option_id"], item["requirement_id"]) == ("O2", "K3"))
    barrier = threading.Barrier(2)

    def send(result: str):
        body = command(expected_run_version=page["run_version"], **{name: target[name] for name in ("target_type", "option_id", "requirement_id", "target_hash")},
                       reference_ids=[], result=result, attestation="I asked the supplier about this myself.")
        with TestClient(app) as client:
            barrier.wait(timeout=HANG_GUARD_SECONDS)
            return client.post(f"{path}/assessments", json=body)

    with ThreadPoolExecutor(max_workers=2) as pool:
        sent = [pool.submit(send, result) for result in ("pass", "fail")]
        taken, refused = sorted((item.result(timeout=HANG_GUARD_SECONDS) for item in sent), key=lambda answer: answer.status_code)
    assert (taken.status_code, refused.status_code, refused.json()["error"]["code"]) == (201, 409, "run_version_conflict"), (taken.text, refused.text)
    with TestClient(app) as client:
        board, decision = client.get(f"{path}/board").json(), client.get(f"{path}/decision").json()
    with factory() as session:
        stored = [session.scalar(select(func.count()).select_from(model)) for model in (CouncilDecision, ReportVersion)]
    assert stored == [2, 2] and decision["version"] == 2 and board["decision_board_sha256"] == board["board_sha256"] == decision["board_sha256"]
    assert [(item["criterion"], item["verdict"]) for item in board["board"]["attestations"]] == [("K3", taken.json()["items"][0]["result"])]
