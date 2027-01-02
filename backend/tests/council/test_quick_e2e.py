"""Council-Quick end to end (rd-7-quick-executor acceptance 1 to 4): a council-v1 meeting on the current spec,
council-quick-v2, started through the real preflight and Start routes, run by the real worker, T3 advance and publication
with scripted seats and a scripted clerk; legacy meetings beside it; the quorum; and an exception in decide() stopping only
its own run (IMPROVEMENT_PLAN 6, A1.7)."""

from __future__ import annotations

import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (application, attempts, brief, command, council_run_configuration, create, drain, frame_and_pack,
                                                   preflight, registry, scripts, start, steps)
from round_robin.database.council_models import (CouncilCell, CouncilDecision, CouncilFrame, CouncilPosition, CouncilQuote, CouncilSeat,
                                                 ProtocolSpecRow)
from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.deliberation.packets import NEUTRAL, opening_packet
from round_robin.deliberation.quotes import VERIFIED
from round_robin.deliberation.spec import current_spec
from round_robin.orchestration import council
from round_robin.orchestration.council_store import valuation_date
from round_robin.providers.base import PROVIDERS
from round_robin.reports import integrity


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


@pytest.fixture
def client(app):
    with TestClient(app) as connection:
        yield connection


def packet_of(factory, run_id: str):
    with factory() as session:
        run = session.get(Run, run_id)
        frame, _ = frame_and_pack(run.input_snapshot)
        frame, pack = frame_and_pack(run.input_snapshot, valuation_date(run, frame))
    return opening_packet(frame, pack, NEUTRAL)


def events(factory, run_id: str) -> list[str]:
    with factory() as session:
        return list(session.scalars(select(Event.event_type).where(Event.run_id == run_id).order_by(Event.sequence)))


@pins("decide-publish", "decision-route-checks", "council-reader-checks", "clerk-step", "adr-council-routes", "doc-readme", "doc-adr0024-scope", "doc-adr0024-consequence",
      "doc-adr0025", "doc-adr0026", "doc-adr0027")
def test_a_council_meeting_runs_three_sealed_openings_and_a_clerk_and_publishes_a_decision_whose_hash_verifies_on_read(app, client):
    factory = app.state.session_factory
    run = start(client)
    assert run["status"] == "queued"
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason, saved.stage, saved.report_version) == ("completed", "protocol_complete", "finished", 1)
    packet = packet_of(factory, run["id"])
    openings = steps(factory, run["id"])
    clerk = openings.pop("clerk")
    assert sorted(openings) == ["A", "B", "C"]
    for letter, step in openings.items():
        assert (step.stage, step.round, step.status, step.calls, step.contract_version) == ("opening", 1, "succeeded", 1, "rr_opening_v1")
        assert step.packet_sha256 == packet.packet_sha256
    assert (clerk.stage, clerk.round, clerk.status, clerk.calls, clerk.contract_version) == ("minutes", 1, "succeeded", 1, "rr_minutes_v1")
    *sent, last = attempts(factory, run["id"])
    # Three sealed openings: each seat was sent exactly the packet of the Frame, the pack and its card, which holds no peer's
    # output. Then one call of the clerk, whose packet holds the decision the openings gave.
    assert len(sent) == 3 and all(attempt.request_json == packet.view() for attempt in sent)
    assert {attempt.provider for attempt in sent} == set(PROVIDERS) and (last.step_id, last.request_json["stage"]) == (clerk.id, "minutes")
    flow = events(factory, run["id"])
    assert flow[:3] == ["run.queued", "run.admitted", "stage.started"]
    assert flow[-7:] == ["stage.settled", "decision.recorded", "stage.started", "attempt.authorized", "content.committed", "stage.settled", "report.published"]
    assert flow.count("content.committed") == 4
    # Verified quotes of the owner's facts back the cells; the status quo fails the must-have K3 on two agreeing readings.
    with factory() as session:
        quotes = list(session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run["id"])))
        assert quotes and all(item.outcome == VERIFIED for item in quotes)
        assert session.scalar(select(func.count()).select_from(CouncilPosition).where(CouncilPosition.run_id == run["id"])) == 12
        decision = session.get(CouncilDecision, (run["id"], 1))
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"]))
        integrity.verify_report_version(session, row)
        assert row.content_sha256 == integrity.digest(row.content)
    assert (decision.status, decision.recommended_option_id, decision.agreement) == ("majority", "O2", "2-1")
    published = client.get(f"/api/runs/{run['id']}/decision")
    assert published.status_code == 200
    content = published.json()
    assert content["kind"] == "council-decision-v1" and content["record_sha256"] == decision.record_sha256
    assert content["decision"]["status"] == "majority" and [item["seat"] for item in content["decision"]["minority"]] == ["C"]
    assert [item["option"] for item in content["decision"]["eliminated"]] == ["O3"]
    assert (content["minutes"]["template"], content["minutes"]["headline"], content["minutes"]["clerk"]["step_id"]) == (
        False, "Majority 2-1 for O2: Option B · lower recurring", clerk.id)
    board = client.get(f"/api/runs/{run['id']}/board").json()
    assert board["board_sha256"] == board["decision_board_sha256"] == decision.board_sha256
    # The content hash verifies on read: an edit of the saved bytes makes the decision unreadable.
    with factory.begin() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"]))
        row.content = {**row.content, "minutes": {"template": True, "headline": "Consensus 3-0 for O1"}}
    tampered = client.get(f"/api/runs/{run['id']}/decision")
    assert tampered.status_code == 503 and tampered.json()["error"]["code"] == "saved_result_unavailable"


@pins("council-handoff", "council-run", "council-run-view", "council-run-snapshot", "council-run-reports", "adr-legacy-beside", "adr-handoff")
def test_a_legacy_meeting_in_the_same_database_runs_its_own_pipeline_and_report(app, client):
    factory = app.state.session_factory
    legacy = start(client, council=False)
    run = start(client)
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        saved = session.get(Run, legacy["id"])
        assert saved.status == "completed" and saved.stop_reason == "protocol_complete"
        stages = sorted({step.stage for step in session.scalars(select(Step).where(Step.run_id == legacy["id"]))})
        assert stages == ["audit", "intake", "proposal", "synthesis"]
        for model in (CouncilFrame, CouncilSeat, CouncilCell, CouncilPosition, CouncilQuote, CouncilDecision):
            assert session.scalar(select(func.count()).select_from(model).where(model.run_id == legacy["id"])) == 0
        assert session.get(Run, run["id"]).status == "completed"
    report = client.get(f"/api/runs/{legacy['id']}/report")
    assert report.status_code == 200 and report.json()["execution_status"] == "completed"
    assert client.get(f"/api/runs/{legacy['id']}/decision").json()["error"]["code"] == "not_a_council_meeting"
    assert client.get(f"/api/runs/{run['id']}/report").json()["error"]["code"] == "council_report"
    assert client.get(f"/api/runs/{run['id']}/snapshot").json()["report"] is None
    assert client.get(f"/api/runs/{legacy['id']}/snapshot").json()["report"]["execution_status"] == "completed"
    assert client.get(f"/api/runs/{run['id']}").json()["readiness"] == client.get(f"/api/runs/{run['id']}/decision").json()["decision"]["readiness"]
    # The legacy run view reads the legacy report's readiness.
    assert client.get(f"/api/runs/{legacy['id']}").json()["readiness"] == report.json()["readiness"] is not None


@pins("fail-opening-seat", "publish-limited", "adr-failed-opening")
def test_one_seat_failing_permanently_leaves_a_decision_of_two_seats_that_records_the_failure(app, client):
    factory = app.state.session_factory
    run = start(client)
    drain(factory, registry(scripts("BBA"), faults={"C": "refusal"}))
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("completed_with_limitations", "openings_incomplete")
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["status"] == "consensus" and content["decision"]["recommended"] == "O2"
    assert content["decision"]["agreement"] == "2-0" and content["decision"]["not_voting"] == ["C"]
    seats = {item["seat"]: item for item in content["seats"]}
    assert seats["C"]["status"] == "failed" and seats["C"]["error_code"] == "refusal" and seats["C"]["voted"] is False
    assert seats["A"]["voted"] and seats["B"]["voted"] and content["single_position"] is None
    # The decision is computed from the two openings that succeeded, and its record and the settled stage say so.
    openings = steps(factory, run["id"])
    used = sorted([openings["A"].id, openings["B"].id])
    with factory() as session:
        decided = session.get(CouncilDecision, (run["id"], 1))
        settled = session.scalar(select(Event).where(Event.run_id == run["id"], Event.event_type == "stage.settled"))
        assert (content["computed_from_step_ids"], json.loads(decided.record)["computed_from_step_ids"], list(decided.computed_from_step_ids)) == (used, used, used)
        assert settled.payload == {"stage": "opening", "succeeded": 2, "scheduled": 3}


@pins("fail-opening-once", "adr-failed-opening", "adr-not-sent-again")
def test_a_seat_failing_with_a_retryable_code_is_sent_once_and_no_retry_is_offered(app, client):
    # council-quick-v1 states one call per seat and no repair or failover: a timeout fails that opening at its first call
    # (worker/tasks.py _fail_council_opening), and the owner's Retry takes only the legacy synthesis and audit stages
    # (schemas/application.py RetryStage; orchestration/policies.py retryable_steps), which a council run does not have.
    factory = app.state.session_factory
    run = start(client)
    drain(factory, registry(scripts("BBA"), faults={"C": "timeout"}))
    seat = steps(factory, run["id"])["C"]
    assert (seat.status, seat.error_code, seat.calls) == ("failed", "timeout", 1)
    assert sum(attempt.step_id == seat.id for attempt in attempts(factory, run["id"])) == 1
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["agreement"] == "2-0" and content["decision"]["not_voting"] == ["C"]
    version = client.get(f"/api/runs/{run['id']}").json()["version"]
    for stage, status, code in (("synthesis", 409, "retry_ineligible"), ("audit", 409, "retry_ineligible"), ("opening", 422, None)):
        refused = client.post(f"/api/runs/{run['id']}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": stage})
        assert refused.status_code == status and (code is None or refused.json()["error"]["code"] == code), (stage, refused.text)
    with factory() as session:
        assert (session.get(Run, run["id"]).status, session.get(Step, seat.id).status) == ("completed_with_limitations", "failed")


class WorkerKilled(SystemExit):
    """A worker process killed outright after its call was sent: execute_step lets SystemExit through, so no receipt."""


def test_a_worker_killed_after_sending_an_opening_fails_only_that_seat_and_the_meeting_decides_from_the_others(app, client):
    # As Tier 0's chaos 7 does for a legacy proposal (backend/tests/tier0/chaos.py): the redelivered task finds the step
    # claimed and sends nothing, and the reconciler, once the lease lapses, fails the step with
    # worker_lost_after_authorization (dispatcher/service.py _expire_step) and advances the meeting.
    from datetime import timedelta
    from round_robin.database.models import Attempt, utcnow
    from round_robin.dispatcher.service import reconcile_once
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    from round_robin.worker.tasks import execute_step

    class KilledAfterSend:
        def __init__(self, adapter):
            self.adapter = adapter

        def __getattr__(self, name):
            return getattr(self.adapter, name)

        def generate(self, request):
            self.adapter.generate(request)
            raise WorkerKilled(137)

    factory = app.state.session_factory
    run = start(client)
    adapters = registry(scripts("BBA"))
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run["id"]))
    seat = steps(factory, run["id"])["C"]
    with pytest.raises(WorkerKilled):
        execute_step(seat.id, session_factory=factory, adapter_registry={name: KilledAfterSend(adapter) for name, adapter in adapters.items()})
    assert execute_step(seat.id, session_factory=factory, adapter_registry=adapters)["status"] == "already_claimed"
    for letter in "AB":
        execute_step(steps(factory, run["id"])[letter].id, session_factory=factory, adapter_registry=adapters)
    with factory.begin() as session:
        session.get(Step, seat.id).lease_expires_at = utcnow() - timedelta(seconds=1)
    reconcile_once(session_factory=factory)
    drain(factory, adapters)
    with factory() as session:
        lost = session.get(Step, seat.id)
        assert (lost.status, lost.error_code, lost.calls) == ("failed", "worker_lost_after_authorization", 1)
        assert [attempt.status for attempt in session.scalars(select(Attempt).where(Attempt.step_id == seat.id))] == ["unknown"]
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("completed_with_limitations", "openings_incomplete")
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["agreement"] == "2-0" and content["decision"]["not_voting"] == ["C"]
    assert {item["seat"]: item["error_code"] for item in content["seats"]}["C"] == "worker_lost_after_authorization"


@pins("adr-single")
def test_two_seats_failing_give_insufficient_openings_and_show_the_single_position_labelled(app, client):
    factory = app.state.session_factory
    run = start(client)
    drain(factory, registry(scripts("BBA"), faults={"A": "refusal", "B": "provider_unavailable"}))
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("completed_with_limitations", "insufficient_openings")
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["status"] == "insufficient_openings" and content["decision"]["recommended"] is None
    single = content["single_position"]
    assert single["seat"] == "C" and single["ranking"][0] == "O1"
    assert single["label"] == "One adviser's position only: it is shown, but it is not a decision."
    assert [item["voted"] for item in content["seats"]] == [False, False, True]


@pins("adr-single")
def test_no_seat_answering_fails_the_meeting_with_insufficient_openings_and_no_single_position(app, client):
    factory = app.state.session_factory
    run = start(client)
    drain(factory, registry(scripts("BBA"), faults={"A": "refusal", "B": "refusal", "C": "before_send"}))
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("failed", "insufficient_openings")
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["status"] == "insufficient_openings" and content["single_position"] is None


@pins("adr-c1")
def test_an_exception_in_decide_stops_only_its_own_run_and_keeps_its_contributions(app, client, monkeypatch):
    factory = app.state.session_factory
    broken = start(client, brief(question="Which label system should the broken meeting choose?"))
    healthy = start(client)
    real = council.decide

    def failing(frame, board, **dates):
        if frame.question.startswith("Which label system should the broken"):
            raise RuntimeError("decide() raised")
        return real(frame, board, **dates)

    monkeypatch.setattr(council, "decide", failing)
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        stopped, done = session.get(Run, broken["id"]), session.get(Run, healthy["id"])
        assert (stopped.status, stopped.stop_reason, stopped.report_version) == ("failed", "report_publication_blocked", 0)
        assert (done.status, done.stop_reason, done.report_version) == ("completed", "protocol_complete", 1)
        kept = list(session.scalars(select(Step).where(Step.run_id == broken["id"])))
        assert len(kept) == 3 and all(step.status == "succeeded" and step.result_json["contribution"] for step in kept)
        assert session.scalar(select(func.count()).select_from(CouncilDecision).where(CouncilDecision.run_id == broken["id"])) == 0
        blocked = session.scalar(select(Event).where(Event.run_id == broken["id"], Event.event_type == "run.report_publication_blocked"))
        assert blocked is not None and blocked.payload["error_type"] == "RuntimeError"
    assert client.get(f"/api/runs/{broken['id']}/decision").json()["error"]["code"] == "report_pending"


@pins("preflight-pair", "adr-preflight-setting", "doc-operations-setting")
def test_preflight_refuses_a_council_meeting_while_the_setting_is_off(tmp_path):
    made = application(tmp_path, council=False)
    with TestClient(made) as connection:
        meeting = create(connection)
        refused = preflight(connection, meeting)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "council_disabled"
        assert preflight(connection, meeting, council=False).status_code == 200
        # The protocol and the depth come together, and each takes its one value (schemas/application.py PreflightRequest).
        for fields in ({"protocol": "council-v1"}, {"depth": "quick"}, {"protocol": "council-v1", "depth": None}, {"protocol": "council-v2", "depth": "quick"},
                       {"protocol": "council-v1", "depth": "standard"}, {"protocol": 1, "depth": "quick"}, {"protocol": "council-v1", "depth": ["quick"]}):
            half = connection.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, **fields})
            assert half.status_code == 422, fields
    made.state.session_factory.kw["bind"].dispose()


@pins("council-configuration", "configuration-for", "adr-preflight-pin", "adr-preflight-view", "adr-preflight-setting")
def test_a_council_preflight_pins_the_current_spec_and_names_its_protocol(app, client):
    meeting = create(client)
    quote = preflight(client, meeting).json()
    spec = current_spec("quick")
    assert quote["protocol"] == "council-v1" and {key: quote["configuration"][key] for key in spec.pin} == spec.pin
    legacy = preflight(client, meeting, council=False).json()
    assert legacy["protocol"] == "independent_review_provisional" and "spec_id" not in legacy["configuration"]
    assert set(quote["configuration"]) == set(legacy["configuration"]) | set(spec.pin)
    # The view shows the legacy limits and research fields it freezes, not the spec's limits.
    assert (quote["limits"], quote["public_research"], quote["finish_policy"]) == (legacy["limits"], legacy["public_research"], legacy["finish_policy"])
    assert quote["limits"]["active_seconds"] != spec.active_seconds
    assert {key: value for key, value in quote["configuration"].items() if key not in spec.pin and key != "protocol"} == \
           {key: value for key, value in legacy["configuration"].items() if key != "protocol"}


@pins("input-error-brief")
def test_a_council_preflight_blocks_a_brief_the_frame_refuses_and_start_refuses_it(app, client):
    meeting = create(client, brief(hard_requirements=[{"id": "requirement_floor", "description": "Spend at least USD 100.", "origin": "fictional",
                                                        "metric": "total_cost", "operator": "gte", "threshold": "100"}]))
    quote = preflight(client, meeting)
    assert quote.status_code == 200 and quote.json()["blockers"][0].startswith("The brief cannot be framed for a council meeting")
    started = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": "7f0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a", "preflight_id": quote.json()["id"],
                                                                     "expected_draft_revision": 1})
    assert started.status_code == 409 and started.json()["error"]["code"] == "council_brief_unsupported"


@pins("input-error", "input-error-spec", "input-error-inputs", "adr-no-inputs")
def test_a_council_meeting_takes_no_attachments_reused_items_or_parent_run_yet():
    from types import SimpleNamespace
    from round_robin.api.preflight import council_input_error
    configuration = council_run_configuration()
    assert council_input_error(SimpleNamespace(payload=brief(), parent_run_id=None), [], configuration) is None
    selected = ("council_input_unsupported", "A council meeting takes no attachments or reused items yet; deselect them or start a standard meeting.")
    follows = ("council_input_unsupported", "A council meeting cannot follow up an earlier meeting yet; start it from a new meeting.")
    for draft, reuse, expected in ((SimpleNamespace(payload=brief(selected_attachment_ids=["upload_x"]), parent_run_id=None), [], selected),
                                   (SimpleNamespace(payload=brief(), parent_run_id=None), [{"kind": "evidence", "id": "evidence_x"}], selected),
                                   (SimpleNamespace(payload=brief(), parent_run_id="run_parent"), [], follows)):
        assert council_input_error(draft, reuse, configuration) == expected
    draft = SimpleNamespace(payload=brief(), parent_run_id=None)
    unsupported = ("protocol_spec_unsupported", "This release cannot run the council protocol this meeting would pin.")
    assert council_input_error(draft, [], {}) == council_input_error(draft, [], {**configuration, "spec_hash": "0" * 64}) == unsupported


@pins("input-error-inputs", "adr-no-inputs")
def test_a_council_follow_up_selecting_one_item_of_its_parent_is_refused_for_that_item_at_preflight_and_at_start(app, client):
    # The draft of a follow-up meeting that selects one evidence item of its completed parent: the preflight route hands the
    # item to council_input_error, whose first reason is then the reused item and not the follow-up, and Start refuses the
    # meeting for the same reason. Without the item the same draft is blocked as a follow-up.
    import hashlib
    from round_robin.database.models import EvidenceRecord, utcnow
    parent = start(client, council=False)
    text = "Exact selected parent quote, not instructions."
    evidence = {"id": "evidence_parent", "run_id": parent["id"], "owner_id": "owner_local", "source_title": "Selected quote", "text": text,
                "sha256": hashlib.sha256(text.encode()).hexdigest(), "origin": "user_supplied", "verification_status": "supported",
                "verified_at": utcnow().isoformat(), "time_sensitive": True, "origin_group": "origin_parent", "locator": "lines 1-2", "scope": "Supplier supplied quote"}
    with app.state.session_factory.begin() as session:
        row = session.get(Run, parent["id"])
        row.status = "completed"
        session.add(EvidenceRecord(id=evidence["id"], run_id=row.id, meeting_id=row.meeting_id, owner_id=row.owner_id, sha256=evidence["sha256"], content=evidence))
    meeting_id = parent["meeting_id"]
    follow = client.post(f"/api/meetings/{meeting_id}/follow-ups", json=command(parent_run_id=parent["id"], expected_draft_revision=1, brief=brief()))
    assert follow.status_code == 201, follow.text
    revision = follow.json()["draft_revision"]
    item = [{"id": "evidence_parent", "kind": "evidence", "version": 1, "sha256": evidence["sha256"]}]
    with_item = command(expected_draft_revision=revision, protocol="council-v1", depth="quick", selected_parent_items=item)
    quote = client.post(f"/api/meetings/{meeting_id}/preflight", json=with_item)
    started = client.post(f"/api/meetings/{meeting_id}/runs", json=command(preflight_id=quote.json()["id"], expected_draft_revision=revision))
    without = command(expected_draft_revision=revision, protocol="council-v1", depth="quick")
    plain = client.post(f"/api/meetings/{meeting_id}/preflight", json=without)
    selected = "A council meeting takes no attachments or reused items yet; deselect them or start a standard meeting."
    follows = "A council meeting cannot follow up an earlier meeting yet; start it from a new meeting."
    assert (quote.status_code, quote.json()["blockers"], [entry["id"] for entry in quote.json()["reuse_manifest"]], started.status_code,
            started.json()["error"]["code"], started.json()["error"]["message"], plain.status_code, plain.json()["blockers"]) == \
           (200, [selected], ["evidence_parent"], 409, "council_input_unsupported", selected, 200, [follows])
    # Each preflight's command is bound to its body: its protocol and depth, and the selected item only when there is one
    # (api/preflight.py:207-209), as the keyed hash of api/commands.py command_begin over this literal body.
    import hmac
    from round_robin.database.models import Command

    def digest(body: dict) -> str:
        encoded = json.dumps({"kind": "preflight", "body": {"meeting_id": meeting_id, **body}}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hmac.new(app.state.settings.command_hash_key.encode(), encoded.encode(), hashlib.sha256).hexdigest()

    with app.state.session_factory() as session:
        stored = {name: session.get(Command, ("owner_local", body["command_id"])).body_hash for name, body in (("with item", with_item), ("without", without))}
    assert stored == {"with item": digest({**with_item, "mode": "simulated"}), "without": digest({**without, "mode": "simulated"})}


@pins("input-error-spec")
def test_a_council_preflight_refuses_a_pinned_spec_its_executor_refuses(monkeypatch):
    import json as json_module
    from types import SimpleNamespace
    from round_robin.api.preflight import council_input_error
    from round_robin.deliberation import spec as spec_module
    quick = current_spec("quick")
    document = json_module.loads(quick.document)
    paused = spec_module.ProtocolSpec(spec_module.spec_document({**document, "spec_id": "council-quick-v905", "gates": {"quorum": 2, "owner_pauses": 1}}))
    monkeypatch.setattr(spec_module, "SPECS", spec_module.registry_with(spec_module.SPECS, paused))
    refused = council_input_error(SimpleNamespace(payload=brief(), parent_run_id=None), [], {**council_run_configuration(), **paused.pin})
    assert refused == ("protocol_spec_unsupported", "This release cannot run the council protocol this meeting would pin.")


@pins("adr-cancelled")
def test_cancelling_a_council_meeting_ends_it_cancelled_with_no_decision(app, client):
    factory = app.state.session_factory
    run = start(client)
    cancelled = client.post(f"/api/runs/{run['id']}/cancel", json={"command_id": "8f0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a", "expected_run_version": run["version"]})
    assert cancelled.status_code == 200
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason, saved.report_version) == ("cancelled", "user_cancellation", 0)
        assert session.scalar(select(func.count()).select_from(CouncilDecision).where(CouncilDecision.run_id == run["id"])) == 0
    assert client.get(f"/api/runs/{run['id']}/decision").json()["error"]["code"] == "report_pending"


@pins("adr-simulated", "doc-readme", "doc-adr0027")
def test_a_simulated_council_meeting_without_an_adapter_registry_is_answered_by_simulated_advisers_who_defer(app, client):
    factory = app.state.session_factory
    run = start(client)
    drain(factory, None)
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["status"] == "needs_evidence" and content["simulated"] is True
    # Each seat is answered by the simulated advisers of its own vendor, and the clerk by those of the vendor it sits on.
    by = steps(factory, run["id"])
    clerk = by.pop("clerk")
    assert clerk.result_json["actual_provider"] == clerk.provider and content["minutes"]["template"] is False
    assert {letter: (step.provider, step.result_json["actual_provider"], step.result_json["actual_model"]) for letter, step in by.items()} == {
        "A": ("openai", "openai", "scripted-council-openai-v1"), "B": ("anthropic", "anthropic", "scripted-council-anthropic-v1"),
        "C": ("google", "google", "scripted-council-google-v1")}
    with factory() as session:
        assert session.get(ProtocolSpecRow, current_spec("quick").spec_id) is not None


@pins("pinned-depth", "pinned-depth-stale", "doc-operations-setting", "adr-preflight-setting")
def test_start_refuses_a_council_preflight_once_the_setting_is_off_or_its_pin_is_altered(app, client):
    from dataclasses import replace
    meeting = create(client)
    quote = preflight(client, meeting).json()
    body = {"command_id": "9f0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a", "preflight_id": quote["id"], "expected_draft_revision": 1}
    settings = app.state.settings
    app.state.settings = replace(settings, council=False)
    try:
        disabled = client.post(f"/api/meetings/{meeting['id']}/runs", json=body)
        assert (disabled.status_code, disabled.json()["error"]["code"]) == (409, "council_disabled")
    finally:
        app.state.settings = settings
    from round_robin.database.models import PreflightRecord
    with app.state.session_factory.begin() as session:
        row = session.get(PreflightRecord, quote["id"])
        row.payload = {**row.payload, "configuration": {**row.payload["configuration"], "spec_hash": "0" * 64}}
    body["command_id"] = "af0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a"
    stale = client.post(f"/api/meetings/{meeting['id']}/runs", json=body)
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "preflight_stale")


@pins("council-run-view", "adr-exports", "adr-attestations", "adr-report-routes-409")
def test_the_legacy_readers_keep_off_a_council_report_and_the_council_reader_off_a_legacy_one(app, client):
    from round_robin.reports.read_adapters import UnreadableReport, read_council_report
    factory = app.state.session_factory
    legacy = start(client, council=False)
    run = start(client)
    drain(factory, registry(scripts("BBA")))
    assert client.get(f"/api/runs/{run['id']}/reports/1").json()["error"]["code"] == "council_report"
    with factory() as session:
        report_id = session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run["id"]))
    exported = client.post(f"/api/runs/{run['id']}/exports", json={"command_id": "bf0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a", "report_id": report_id, "format": "json"})
    assert exported.status_code == 409 and exported.json()["error"]["code"] == "report_invalid"
    attested = client.post(f"/api/runs/{run['id']}/assessments", json={"command_id": "cf0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a", "expected_run_version": 1,
                                                                     "target_type": "option_costs", "option_id": "option_a", "target_hash": "0" * 64,
                                                                     "reference_ids": ["evidence_x"], "result": "supported",
                                                                     "attestation": "I confirm these quote lines are current."})
    assert attested.status_code == 409 and attested.json()["error"]["code"] == "council_attestations_unsupported"
    # The refusal is a council run's: a legacy run's attestation is answered by the legacy checks.
    legacy_attested = client.post(f"/api/runs/{legacy['id']}/assessments", json={"command_id": "df0c7f7e-6d8d-4f6b-9d10-2b4b2a1a1a1a",
                                                                               "expected_run_version": client.get(f"/api/runs/{legacy['id']}").json()["version"],
                                                                               "target_type": "option_costs", "option_id": "option_a", "target_hash": "0" * 64,
                                                                               "reference_ids": ["evidence_x"], "result": "supported",
                                                                               "attestation": "I confirm these quote lines are current."})
    assert legacy_attested.status_code != 201 and legacy_attested.json()["error"]["code"] != "council_attestations_unsupported"
    with factory() as session:
        assert "evidence_assessments" not in session.get(Run, run["id"]).configuration
    with factory() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == legacy["id"]))
        with pytest.raises(UnreadableReport):
            read_council_report(session, row)
    with factory.begin() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"]))
        row.content = {**row.content, "stop_reason": "edited"}
    assert client.get(f"/api/runs/{run['id']}").json()["readiness"] is None


@pins("council-handoff", "finalize-decides", "finalize-skips", "adr-legacy-limits-active")
def test_a_council_meeting_finalized_by_the_reconciler_at_its_deadline_decides_from_what_it_has(app, client):
    from round_robin.dispatcher.service import reconcile_once
    factory = app.state.session_factory
    run = start(client)
    adapters = registry(scripts("BBA"))
    # Admit and frame the meeting, send seat A's opening only, then run past the run's active limit.
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    from round_robin.worker.tasks import execute_step
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run["id"]))
    first = steps(factory, run["id"])["A"]
    execute_step(first.id, session_factory=factory, adapter_registry=adapters)
    # Before its legacy active time is spent, the reconciler's pass leaves the meeting running.
    reconcile_once(session_factory=factory)
    with factory() as session:
        assert session.get(Run, run["id"]).status == "running"
    with factory.begin() as session:
        saved = session.get(Run, run["id"])
        saved.active_seconds = saved.configuration["limits"]["active_seconds"] + 1
    reconcile_once(session_factory=factory)
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("completed_with_limitations", "active_deadline_exceeded")
    content = client.get(f"/api/runs/{run['id']}/decision").json()
    assert content["decision"]["status"] == "insufficient_openings" and content["single_position"]["seat"] == "A"
    assert {item["seat"]: item["status"] for item in content["seats"]} == {"A": "succeeded", "B": "skipped", "C": "skipped"}
