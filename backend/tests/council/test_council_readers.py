"""The legacy readers a council run passes through (rd-7-quick-executor), each held to the rule it applies to a legacy run:
the run view reports a ready or no-feasible decision only through its validity date in its timezone (docs/adr/0018), for
a council decision as for a legacy report; a council report whose readiness, valuation timezone or decision_valid_through
api/events.py council_validity refuses is reported with no readiness; the decision route finds its version as the
legacy current-report route does; the decision and Board routes answer each damage of stored state that DAMAGE lists as
it states, and the decision route a version nested too deep to copy with 503; each run route of the API answers a
council run as ROUTES states, and the shared checks answer a council run as a legacy one in the same state; a legacy
follow-up of a council meeting says the prior report is unavailable; each seat's opening, alone, fails the Board's and
the decision's checks as SEAT_CHANGES' table states; the decision route, the Board route and the run view answer each
damage of each stored column of COLUMNS as the table states; each error type of api/council_views.py UNREADABLE answers
503 and the two of OTHER_ERRORS do not; the decision reader refuses a report whose named contributions do not verify, and
logs why; and a report saved before the decision record existed is read as it was published. No test here takes a date from
the wall clock: each one that depends on today fixes api/events.py utcnow.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from time import monotonic
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, text

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (TOO_DEEP, advanced, application, brief, broken_ledger, command, drain, on_v1, over_budget_brief,  # noqa: F401
                                                   registry, scripts, sealed, start, unreadable_json)
from backend.tests.council.simulator_support import Text, hostile_values
from backend.tests.hang_guard import HANG_GUARD_SECONDS
from round_robin.api import events
from round_robin.database.models import BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.orchestration.budget import aware
from round_robin.orchestration.saved_state import SavedStateUnreadable
from round_robin.reports import integrity
from round_robin.reports.integrity import IntegrityFailure
from round_robin.reports.read_adapters import UnreadableReport, read_council_report

#: The meetings of this module run council-quick-v1: what it reads are the openings and the decision.
pytestmark = pytest.mark.usefixtures("on_v1")
PHOENIX, TOKYO = "America/Phoenix", "Asia/Tokyo"
READINESS = ("ready_to_choose", "conditional", "no_feasible_option", "insufficient_evidence")
LEDGER = "The current report and usage are unavailable because saved accounting records could not be verified."
SAVED_STATE = "The current report is unavailable because saved state could not be verified."
PENDING = "A saved report is not available yet"


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def newest(factory, run_id: str) -> dict:
    with factory() as session:
        return session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1)).content


def at(day: date, zone: str, hour: int, minute: int) -> datetime:
    """The UTC instant of ``hour``:``minute`` on ``day`` in ``zone``."""
    return datetime.combine(day, time(hour, minute), ZoneInfo(zone)).astimezone(timezone.utc)


def clock(monkeypatch, instant: datetime) -> None:
    monkeypatch.setattr(events, "utcnow", lambda: instant)


def views(client, run: dict, *, snapshot: bool = True) -> tuple:
    """The readiness of ``run`` in each view that embeds the run view: GET run, the snapshot's run (unless ``snapshot`` is
    false: the snapshot also holds a legacy run's report, so a damaged one fails the whole snapshot, while a council run's
    holds none), the meeting view's runs and the meeting's runs list."""
    meeting = client.get(f"/api/meetings/{run['meeting_id']}").json()
    listed = client.get(f"/api/meetings/{run['meeting_id']}/runs").json()["items"]
    found = [client.get(f"/api/runs/{run['id']}").json()["readiness"], next(item for item in meeting["runs"] if item["id"] == run["id"])["readiness"],
             next(item for item in listed if item["id"] == run["id"])["readiness"]]
    if snapshot:
        found.insert(1, client.get(f"/api/runs/{run['id']}/snapshot").json()["run"]["readiness"])
    return tuple(found)


def answer(response) -> tuple:
    """A route's status, and its error's code, retry scope and message (None for a success)."""
    error = response.json().get("error") if response.status_code >= 400 else None
    return (response.status_code, *((error["code"], error["retry_scope"], error["message"]) if error else (None, None, None)))


def validity(content: dict, council: bool) -> date:
    return date.fromisoformat(content["decision"]["decision_valid_through"] if council else content["evidence_valid_through"])


# --- the run view's readiness (docs/adr/0018) ---------------------------------------------------------------------------


@pins("certified-values", "certified-expiry", "report-readiness", "report-readiness-council", "report-readiness-legacy", "report-readiness-certified",
      "council-validity", "publish-validity", "adr-readiness", "doc-adr0018")
def test_a_council_decision_is_reported_ready_only_through_its_validity_date_as_a_legacy_report_is(app, monkeypatch):
    factory = app.state.session_factory
    found, kept, cleared = {}, ("no_feasible_option",) * 4, (None,) * 4
    with TestClient(app) as client:
        runs = {}
        # An owner queues at most three meetings (configuration.py max_queued_per_owner): each zone's pair is drained first.
        for zone in (PHOENIX, TOKYO):
            runs.update({(zone, kind): start(client, {**over_budget_brief(), "timezone": zone}, council=kind == "council") for kind in ("council", "legacy")})
            drain(factory, registry(scripts("BBA")))
        for (zone, kind), run in runs.items():
            content = newest(factory, run["id"])
            through = validity(content, kind == "council")
            assert (content["valuation_timezone"], content["decision"]["readiness"] if kind == "council" else content["readiness"]) == (zone, "no_feasible_option")
            if kind == "council":
                with factory() as session:
                    admitted = aware(session.get(Run, run["id"]).first_admitted_at).astimezone(ZoneInfo(zone)).date()
                # Its valuation date is its first admission's day in the Frame's timezone, the brief's; an undated quote holds 30 days.
                assert (content["valuation_date"], through) == (admitted.isoformat(), admitted + timedelta(days=30))
            # The validity date's last minute and the next day's first, in each zone: UTC is on the next day at Phoenix's
            # last minute (UTC-7) and still on the validity date at Tokyo's first minute after it (UTC+9).
            for label, instant in (("valued", at(through - timedelta(days=30), zone, 12, 0)), ("last minute", at(through, zone, 23, 59)),
                                   ("next day", at(through + timedelta(days=1), zone, 0, 1)), ("a year on", at(through + timedelta(days=366), zone, 12, 0))):
                clock(monkeypatch, instant)
                found[(zone, kind, label)] = views(client, run)
    assert found == {(zone, kind, label): kept if label in ("valued", "last minute") else cleared for zone in (PHOENIX, TOKYO) for kind in ("council", "legacy")
                     for label in ("valued", "last minute", "next day", "a year on")}


@pins("certified-values", "certified", "certified-zone", "certified-expiry", "certified-kept", "council-validity-date", "report-readiness-certified")
def test_the_run_view_reports_each_readiness_of_a_council_decision_by_its_validity_date(app, monkeypatch):
    factory = app.state.session_factory
    # 23:30 on 1 March 2027 in Phoenix is 06:30 on 2 March in UTC and 15:30 on 2 March in Tokyo.
    clock(monkeypatch, at(date(2027, 3, 1), PHOENIX, 23, 30))
    dates = {"none": None, "yesterday": "2027-02-28", "today": "2027-03-01", "tomorrow": "2027-03-02"}
    found, version = {}, 1
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        first = newest(factory, run["id"])
        for readiness in READINESS:
            for label, expiry in dates.items():
                version += 1
                with factory.begin() as session:
                    sealed(session, run["id"], version, {"decision": {**first["decision"], "readiness": readiness, "decision_valid_through": expiry}})
                found[(readiness, label)] = client.get(f"/api/runs/{run['id']}").json()["readiness"]
    assert found == {("ready_to_choose", "none"): "ready_to_choose", ("ready_to_choose", "yesterday"): None, ("ready_to_choose", "today"): "ready_to_choose",
                     ("ready_to_choose", "tomorrow"): "ready_to_choose", ("conditional", "none"): "conditional", ("conditional", "yesterday"): "conditional",
                     ("conditional", "today"): "conditional", ("conditional", "tomorrow"): "conditional",
                     ("no_feasible_option", "none"): "no_feasible_option", ("no_feasible_option", "yesterday"): None,
                     ("no_feasible_option", "today"): "no_feasible_option", ("no_feasible_option", "tomorrow"): "no_feasible_option",
                     ("insufficient_evidence", "none"): "insufficient_evidence", ("insufficient_evidence", "yesterday"): "insufficient_evidence",
                     ("insufficient_evidence", "today"): "insufficient_evidence", ("insufficient_evidence", "tomorrow"): "insufficient_evidence"}
    # The rule itself, for any report kind: a report that names no timezone keeps no ready or no-feasible readiness.
    table = {("ready_to_choose", PHOENIX, None): "ready_to_choose", ("ready_to_choose", PHOENIX, "2027-02-28"): None,
             ("ready_to_choose", PHOENIX, "2027-03-01"): "ready_to_choose", ("no_feasible_option", PHOENIX, "2027-02-28"): None,
             ("no_feasible_option", PHOENIX, "2027-03-02"): "no_feasible_option", ("conditional", PHOENIX, "2027-02-28"): "conditional",
             ("insufficient_evidence", PHOENIX, "2027-02-28"): "insufficient_evidence", (None, PHOENIX, "2027-02-28"): None,
             ("ready_to_choose", None, "2027-03-02"): None, ("ready_to_choose", "", None): None, ("no_feasible_option", None, None): None,
             ("no_feasible_option", "", "2027-03-02"): None, ("conditional", None, "2027-02-28"): "conditional", ("insufficient_evidence", "", None): "insufficient_evidence",
             ("ready_to_choose", TOKYO, "2027-03-01"): None, ("ready_to_choose", TOKYO, "2027-03-02"): "ready_to_choose"}
    assert {key: events._certified(*key) for key in table} == table
    assert events.CERTIFIED == frozenset({"ready_to_choose", "no_feasible_option"})


def placed(content: dict, where: str, value: object) -> object:
    """``content`` with ``value`` at ``where``: the content itself, its decision, or a field of either."""
    if where == "content":
        return value
    if where in ("decision", "valuation_timezone"):
        return {**content, where: value}
    return {**content, "decision": {**content["decision"], where: value}}


@pins("council-validity", "council-validity-readiness", "council-validity-zone", "council-validity-date", "council-validity-exact",
      "council-validity-refused", "report-readiness-council", "adr-readiness-form")
def test_a_council_report_whose_readiness_zone_or_validity_date_is_not_of_its_publishers_form_is_reported_with_no_readiness(app, monkeypatch):
    factory = app.state.session_factory
    with TestClient(app) as client:
        # The sample brief's meeting decides a majority, conditional: the readiness the run view shows unless the parse refuses.
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        first = newest(factory, run["id"])
        assert (first["decision"]["readiness"], client.get(f"/api/runs/{run['id']}").json()["readiness"]) == ("conditional", "conditional")
        decision = first["decision"]
        changes = {"no zone": {"valuation_timezone": None}, "a zone zoneinfo does not load": {"valuation_timezone": "America"},
                   "a zone of 65 characters": {"valuation_timezone": "A" * 65},
                   # zoneinfo itself recurses past the interpreter's limit on this one (RecursionError): the bound refuses it first.
                   "a zone of 301 parts": {"valuation_timezone": "a/" * 300 + "a"},
                   "an unknown readiness": {"decision": {**decision, "readiness": "ready"}},
                   "a readiness in capitals": {"decision": {**decision, "readiness": "CONDITIONAL"}},
                   "a basic-form date": {"decision": {**decision, "decision_valid_through": "20990101"}},
                   "a week date": {"decision": {**decision, "decision_valid_through": "2099-W01-1"}},
                   "a date and time": {"decision": {**decision, "decision_valid_through": "2099-01-01T00:00:00"}},
                   "a date as a number": {"decision": {**decision, "decision_valid_through": 20990101}},
                   "a decision that is a list": {"decision": ["x"]}, "no decision": {"decision": None}}
        failures, version = [], 1
        for label, change in changes.items():
            version += 1
            with factory.begin() as session:
                sealed(session, run["id"], version, change)
            response = client.get(f"/api/runs/{run['id']}")
            if (response.status_code, response.json().get("readiness")) != (200, None):
                failures.append((label, response.status_code, response.text[:160]))
        assert failures == []
    # The parse itself, over the shared hostile set and these forms at each field it reads: it never raises, and it gives
    # (None, None, None) for each value but a decision_valid_through of None, which nothing bounding the decision gives.
    forms = {"valuation_timezone": ("", "America", "America/", "../x", "A" * 65, "a/" * 300 + "a", "zone.tab", "America/Phoenix\x00", Text(PHOENIX)),
             "readiness": ("ready", "CONDITIONAL", " conditional", Text("conditional"), 1, None),
             "decision_valid_through": ("20270120", "2027-W03-3", "+2027-01-20", "2027-1-20", "\uff12\uff10\uff12\uff17-01-20", "2027-01-20T00:00",
                                        "2027-01-20 ", Text("2027-01-20"), date(2027, 1, 20), 20270120)}
    refused = []
    for where in ("content", "decision", "readiness", "decision_valid_through", "valuation_timezone"):
        for label, value in [*hostile_values().items(), *((f"form {index}", value) for index, value in enumerate(forms.get(where, ())))]:
            try:
                got = events.council_validity(placed(first, where, value))
            except Exception as error:  # noqa: BLE001 - the sweep reports each error
                refused.append((where, label, type(error).__name__))
                continue
            if got != (None, None, None) and not (where == "decision_valid_through" and value is None):
                refused.append((where, label, "accepted"))
    assert refused == []
    expiry = decision["decision_valid_through"]
    assert events.council_validity(first) == ("conditional", PHOENIX, expiry)
    assert events.council_validity(placed(first, "decision_valid_through", None)) == ("conditional", PHOENIX, None)
    assert events.council_validity(placed(first, "valuation_timezone", TOKYO)) == ("conditional", TOKYO, expiry)
    assert [events.council_validity(placed(first, "readiness", readiness))[0] for readiness in READINESS] == list(READINESS)
    # The bound is the Frame's, 64 characters (domain/frame.py MAX_TIMEZONE): no zone that long exists, so a stand-in for
    # zoneinfo loads two such names; the parse takes the one of 64 characters and refuses the one of 65 before loading it.
    real = events.ZoneInfo
    monkeypatch.setattr(events, "ZoneInfo", lambda key: real("UTC") if key in ("Z" * 64, "Z" * 65) else real(key))
    assert [events.council_validity(placed(first, "valuation_timezone", "Z" * length))[1] for length in (64, 65)] == ["Z" * 64, None]
    # zoneinfo raises an OSError (PermissionError) for a zone file it finds but cannot read, a ValueError for a key that is
    # not a normalized relative path, and ZoneInfoNotFoundError for one it does not find; a stand-in raises each.
    raised = {"Z/unreadable": PermissionError, "Z/denormal": ValueError, "Z/missing": events.ZoneInfoNotFoundError}

    def loading(key):
        raise raised[key](key)

    monkeypatch.setattr(events, "ZoneInfo", loading)
    assert [events.council_validity(placed(first, "valuation_timezone", key)) for key in raised] == [(None, None, None)] * 3


# --- the current report ---------------------------------------------------------------------------------------------------


def damaged(factory, run_id: str, how: str) -> None:
    """Break the run's ledger, flag its saved state unreadable, or both; ``"repaired"`` undoes either."""
    with factory.begin() as session:
        run = session.get(Run, run_id)
        if how in ("ledger", "both"):
            broken_ledger(session, run)
        if how in ("saved state", "both"):
            run.configuration = {**run.configuration, "saved_state_unavailable": True}
        if how == "repaired":
            broken = session.get(BudgetOperation, f"broken_{run_id}")
            if broken is not None:
                session.delete(broken)
            run.configuration = {key: value for key, value in run.configuration.items() if key != "saved_state_unavailable"}


@pins("decision-route-current", "current-report-row", "current-report-ledger", "current-report-saved-state", "current-report-pending")
def test_the_decision_route_answers_as_the_current_report_route_when_its_run_does_not_verify(app):
    factory = app.state.session_factory
    found = {}
    with TestClient(app) as client:
        waiting = {"council": start(client), "legacy": start(client, council=False)}
        found["no report"] = (answer(client.get(f"/api/runs/{waiting['council']['id']}/decision")),
                              answer(client.get(f"/api/runs/{waiting['legacy']['id']}/report")))
        drain(factory, registry(scripts("BBA")))
        published = {"council": start(client), "legacy": start(client, council=False)}
        drain(factory, registry(scripts("BBA")))
        for how in ("ledger", "saved state", "both"):
            for run in published.values():
                damaged(factory, run["id"], how)
            found[how] = (answer(client.get(f"/api/runs/{published['council']['id']}/decision")),
                          answer(client.get(f"/api/runs/{published['legacy']['id']}/report")),
                          client.get(f"/api/runs/{published['council']['id']}").json()["readiness"],
                          client.get(f"/api/runs/{published['legacy']['id']}").json()["readiness"])
            for run in published.values():
                damaged(factory, run["id"], "repaired")
        assert answer(client.get(f"/api/runs/{published['council']['id']}/decision"))[0] == 200
    ledger, saved_state = (503, "ledger_integrity_failed", "read", LEDGER), (503, "saved_state_integrity_failed", "read", SAVED_STATE)
    assert found == {"no report": ((404, "report_pending", "read", PENDING),) * 2, "ledger": (ledger, ledger, None, None),
                     "saved state": (saved_state, saved_state, None, None), "both": (ledger, ledger, None, None)}


#: Each damage of a published council meeting's stored state, after its run and its meeting, whether it is SQLite's only,
#: and what GET .../decision and GET .../board then answer. ``{unreadable}`` is meeting_support.py unreadable_json's value
#: for the database (text cut short on SQLite, JSON too deep to decode on PostgreSQL); ``:deep`` is its TOO_DEEP, which
#: SQLite stores as text.
DAMAGE = {
    "a cell's handles a number": ("UPDATE cells SET handles = '5' WHERE run_id = :run", False, ("ok", "unreadable")),
    "a cell's handles null": ("UPDATE cells SET handles = 'null' WHERE run_id = :run", False, ("ok", "unreadable")),
    "the finish hold's metadata a number": ("UPDATE budget_operations SET metadata_json = '5' WHERE run_id = :run AND kind = 'finish_hold'", False,
                                            ("ledger", "ok")),
    "the finish hold's metadata that does not decode": ("UPDATE budget_operations SET metadata_json = {unreadable} WHERE run_id = :run AND kind = 'finish_hold'",
                                                        False, ("unreadable", "ok")),
    "an opening's result that does not decode": ("UPDATE steps SET result_json = {unreadable} WHERE run_id = :run AND role_slot_id = 'A'", False,
                                                 ("unreadable", "unreadable")),
    "an opening's result nested past the reader on SQLite": ("UPDATE steps SET result_json = :deep WHERE run_id = :run AND role_slot_id = 'A'", True,
                                                             ("unreadable", "unreadable")),
}


@pins("route-refusals-503", "adr-council-routes-503")
def test_the_decision_and_board_routes_answer_503_for_stored_state_that_does_not_decode_or_verify(app):
    factory = app.state.session_factory
    sqlite = factory.kw["bind"].dialect.name == "sqlite"
    meaning = {"ok": (200, None, None), "unreadable": (503, "saved_result_unavailable", "read"), "ledger": (503, "ledger_integrity_failed", "read")}
    found, expected = {}, {}
    with TestClient(app) as client:
        for name, (statement, sqlite_only, outcomes) in DAMAGE.items():
            if sqlite_only and not sqlite:
                continue
            run = start(client)
            drain(factory, registry(scripts("BBA")))
            value, parameters = unreadable_json(factory)
            with factory.begin() as session:
                session.execute(text(statement.replace("{unreadable}", value)), {"run": run["id"], "deep": TOO_DEEP, **parameters})
            found[name] = tuple(answer(client.get(f"/api/runs/{run['id']}/{route}"))[:3] for route in ("decision", "board"))
            expected[name] = tuple(meaning[outcome] for outcome in outcomes)
    assert found == expected and len(found) == (6 if sqlite else 5)


@pins("council-reader", "adr-council-routes-503")
def test_a_sealed_council_version_nested_too_deep_to_copy_is_read_as_unreadable(app):
    # The reader copies the version it returns; a version nested past what the interpreter can copy is unreadable, as the
    # legacy reader makes one (reports/read_adapters.py read_runtime_report), not an error of the route.
    factory = app.state.session_factory
    found = {}
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        for version, depth in ((2, 200), (3, 900), (4, 3_000)):
            nested: list = []
            for _ in range(depth):
                nested = [nested]
            with factory.begin() as session:
                sealed(session, run["id"], version, {"extra": nested})
            view = client.get(f"/api/runs/{run['id']}")
            found[depth] = (view.status_code, view.json().get("readiness"), client.get(f"/api/runs/{run['id']}/snapshot").status_code,
                            answer(client.get(f"/api/runs/{run['id']}/decision"))[:3])
        # The reader itself refuses each version nested too deep to copy, and returns the one it can copy as published.
        with factory() as session:
            for version, depth in ((2, 200), (3, 900), (4, 3_000)):
                row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"], ReportVersion.version == version))
                try:
                    found[depth] += (read_council_report(session, row) == row.content,)
                except UnreadableReport:
                    found[depth] += ("UnreadableReport",)
    unreadable = (200, None, 200, (503, "saved_result_unavailable", "read"), "UnreadableReport")
    assert found == {200: (200, "conditional", 200, (200, None, None), True), 900: unreadable, 3_000: unreadable}


# --- every run route, and the shared checks --------------------------------------------------------------------------------


def post(path: str, body):
    def request(client, run, context):
        return client.post(f"/api/runs/{run['id']}/{path}", json=body(client, run, context))
    return request


def get(path: str, **query):
    def request(client, run, context):
        return client.get(f"/api/runs/{run['id']}{path}".format(**context), params=query or None)
    return request


def version(client, run) -> int:
    return client.get(f"/api/runs/{run['id']}").json()["version"]


ATTESTATION = {"target_type": "option_costs", "option_id": "option_a", "target_hash": "0" * 64, "reference_ids": ["evidence_x"], "result": "supported",
               "attestation": "I confirm these quote lines are current."}
#: Each operation of the API under /api/runs/{run_id}: its request with a valid body, and its answer (status and error code)
#: for a council run that has published and for one whose openings are still pending; None where the request is not made.
#: Cancel comes last, as it changes the run.
ROUTES = {
    ("get", "/api/runs/{run_id}"): (get(""), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/snapshot"): (get("/snapshot"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/events"): (get("/events"), (200, None), (200, None)),
    # The stream ends once the run has ended and its events are sent (api/events.py stream_events); while the meeting
    # runs it stays open, so it is not requested then.
    ("get", "/api/runs/{run_id}/stream"): (get("/stream"), (200, None), None),
    ("get", "/api/runs/{run_id}/messages"): (get("/messages"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/measurements"): (get("/measurements"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/sources"): (get("/sources"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/sources/{source_id}"): (get("/sources/{source_id}"), (404, "not_found"), (404, "not_found")),
    ("get", "/api/runs/{run_id}/claims"): (get("/claims"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/assessments"): (get("/assessments"), (200, None), (200, None)),
    ("get", "/api/runs/{run_id}/decision"): (get("/decision"), (200, None), (404, "report_pending")),
    ("get", "/api/runs/{run_id}/board"): (get("/board"), (200, None), (200, None)),
    # The legacy reader refuses a council report version, as for an export (docs/adr/0029, Known limits).
    ("get", "/api/runs/{run_id}/calculations/{calculation_id}"): (get("/calculations/C1"), (409, "report_invalid"), (404, "not_found")),
    ("get", "/api/runs/{run_id}/report"): (get("/report"), (409, "council_report"), (409, "council_report")),
    ("get", "/api/runs/{run_id}/reports/{version}"): (get("/reports/1"), (409, "council_report"), (409, "council_report")),
    ("post", "/api/runs/{run_id}/assessments"): (post("assessments", lambda client, run, context: {"command_id": str(uuid4()),
                                                                                                     "expected_run_version": version(client, run), **ATTESTATION}),
                                                 (409, "council_attestations_unsupported"), (409, "council_attestations_unsupported")),
    ("post", "/api/runs/{run_id}/exports"): (post("exports", lambda client, run, context: {"command_id": str(uuid4()), "report_id": context["report_id"],
                                                                                           "format": "json"}), (409, "report_invalid"), (409, "report_pending")),
    ("post", "/api/runs/{run_id}/clarifications"): (post("clarifications", lambda client, run, context: {"command_id": str(uuid4()),
                                                                                                          "expected_run_version": version(client, run),
                                                                                                          "brief": brief()}),
                                                    (409, "clarification_stale"), (409, "clarification_stale")),
    ("post", "/api/runs/{run_id}/retries"): (post("retries", lambda client, run, context: {"command_id": str(uuid4()), "expected_run_version": version(client, run),
                                                                                           "stage": "synthesis"}), (409, "retry_ineligible"), (409, "retry_ineligible")),
    ("post", "/api/runs/{run_id}/cancel"): (post("cancel", lambda client, run, context: {"command_id": str(uuid4()), "expected_run_version": version(client, run)}),
                                            (200, None), (200, None)),
}


def differential(factory, client, monkeypatch, runs: dict) -> dict:
    """The shared checks' answers for each run of ``runs`` (council and legacy, both published on the over-budget brief) in
    each state: the run view's readiness in GET run, the meeting view and the runs list, and the current-report route's
    status and code."""
    route = {"council": "decision", "legacy": "report"}
    found = {}

    def read(state: str, instant=None) -> None:
        for kind, run in runs.items():
            through = validity(newest(factory, run["id"]), kind == "council")
            clock(monkeypatch, instant(through) if instant else at(through - timedelta(days=30), PHOENIX, 12, 0))
            found[(state, kind)] = (views(client, run, snapshot=False), answer(client.get(f"/api/runs/{run['id']}/{route[kind]}"))[:2])

    read("fresh")
    read("expired", lambda through: at(through + timedelta(days=366), PHOENIX, 12, 0))
    for how in ("ledger", "saved state"):
        for run in runs.values():
            damaged(factory, run["id"], how)
        read(how)
        for run in runs.values():
            damaged(factory, run["id"], "repaired")
    for run in runs.values():
        with factory.begin() as session:
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run["id"]))
            row.content = {**row.content, "stop_reason": "edited"}
    read("tampered")
    return found


@pins("report-readiness-unreadable", "report-readiness-none", "council-run-view", "current-report-ledger", "current-report-saved-state",
      "adr-report-routes-409", "adr-exports", "adr-attestations")
def test_each_run_route_answers_a_council_run_as_its_table_states_and_each_shared_gate_as_for_a_legacy_run(app, monkeypatch, caplog):
    factory = app.state.session_factory
    operations = {(method, path) for path, items in app.openapi()["paths"].items() if path == "/api/runs/{run_id}" or path.startswith("/api/runs/{run_id}/")
                  for method in items}
    # A run route added to the API without an answer here fails this test.
    assert set(ROUTES) == operations
    found, expected = {}, {}
    with TestClient(app) as client:
        completed = start(client)
        drain(factory, registry(scripts("BBA")))
        waiting = start(client)
        advanced(factory, waiting["id"])
        with factory() as session:
            report_id = session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == completed["id"]))
        # Before its first report version, a council run's view reads no report and so logs no integrity failure.
        with caplog.at_level(logging.WARNING, logger="round_robin.reports.read_adapters"):
            assert client.get(f"/api/runs/{waiting['id']}").json()["readiness"] is None
        assert [record.getMessage() for record in caplog.records if record.name == "round_robin.reports.read_adapters"] == []
        for name, run, index, context in (("completed", completed, 1, {"report_id": report_id}), ("waiting", waiting, 2, {"report_id": "report_missing"})):
            for operation, (request, *answers) in ROUTES.items():
                if answers[index - 1] is None:
                    continue
                response = request(client, run, {"source_id": "E1", **context})
                expected[(name, operation)] = answers[index - 1]
                found[(name, operation)] = answer(response)[:2]
        snapshot = client.get(f"/api/runs/{completed['id']}/snapshot").json()
        assert (snapshot["report"], snapshot["retry_eligible"], snapshot["retryable_stages"], snapshot["change_summary"]) == (None, False, [], [])
        assert found == expected
        drain(factory, registry(scripts("BBA")))
        # The cancelled meeting ends with no decision, and its decision route says so as the legacy route does.
        assert (client.get(f"/api/runs/{waiting['id']}").json()["status"], answer(client.get(f"/api/runs/{waiting['id']}/decision"))) == \
            ("cancelled", (404, "report_pending", "read", PENDING))
        pair = {"council": start(client, over_budget_brief()), "legacy": start(client, over_budget_brief(), council=False)}
        drain(factory, registry(scripts("BBA")))
        gates = differential(factory, client, monkeypatch, pair)
    kept, cleared = ("no_feasible_option",) * 3, (None,) * 3
    assert {state: gates[(state, "council")] for state, _ in gates} == {
        "fresh": (kept, (200, None)), "expired": (cleared, (200, None)), "ledger": (cleared, (503, "ledger_integrity_failed")),
        "saved state": (cleared, (503, "saved_state_integrity_failed")), "tampered": (cleared, (503, "saved_result_unavailable"))}
    mismatches = [(state, gates[(state, "council")], gates[(state, "legacy")]) for state, kind in gates if kind == "council"
                  and gates[(state, "council")] != gates[(state, "legacy")]]
    assert mismatches == []


# --- a legacy follow-up -------------------------------------------------------------------------------------------------------


@pins("adr-follow-up")
def test_a_legacy_follow_up_of_a_council_meeting_says_the_prior_report_is_unavailable(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        parent = start(client)
        drain(factory, registry(scripts("BBA")))
        meeting = client.get(f"/api/meetings/{parent['meeting_id']}").json()
        followed = client.post(f"/api/meetings/{parent['meeting_id']}/follow-ups",
                               json=command(parent_run_id=parent["id"], expected_draft_revision=meeting["draft_revision"], brief=brief()))
        assert followed.status_code == 201, followed.text
        revision = followed.json()["draft_revision"]
        quote = client.post(f"/api/meetings/{parent['meeting_id']}/preflight", json=command(expected_draft_revision=revision))
        assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
        started = client.post(f"/api/meetings/{parent['meeting_id']}/runs", json=command(preflight_id=quote.json()["id"], expected_draft_revision=revision))
        assert started.status_code == 202, started.text
        drain(factory, registry(scripts("BBA")))
        child = client.get(f"/api/runs/{started.json()['id']}").json()
        report = client.get(f"/api/runs/{child['id']}/report").json()
    assert (child["parent_run_id"], child["status"]) == (parent["id"], "completed")
    # The parent's brief is read and compared; its council report is not (orchestration/controller.py _parent_context reads it
    # with the legacy reader, which refuses it).
    assert report["change_summary"] == ["Historical time-sensitive evidence is not treated as current merely because it appeared in the parent run.",
                                        "The prior report is unavailable; its recommendation and readiness were not compared."]


# --- each seat's opening, alone (rd-7 round 6) --------------------------------------------------------------------------


def write_json(factory, table: str, column: str, where: str, parameters: dict, value: str) -> None:
    """Set ``column`` of the rows of ``table`` that ``where`` selects to the JSON text ``value``, as the database stores it."""
    cast = ":value" if factory.kw["bind"].dialect.name == "sqlite" else "CAST(:value AS json)"
    with factory.begin() as session:
        session.execute(text(f"UPDATE {table} SET {column} = {cast} WHERE {where}"), {**parameters, "value": value})


def commit_event(session, run_id: str, step_id: str) -> Event:
    return next(item for item in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed"))
                if isinstance(item.payload, dict) and item.payload.get("step_id") == step_id)


def opening_snapshot(factory, run_id: str, letter: str) -> tuple:
    """What a change to one seat's opening touches: the step's saved result, its digest and packet hash, and its
    content.committed event, whole."""
    with factory() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == letter))
        event = commit_event(session, run_id, step.id)
        return (step.id, json.dumps(step.result_json, sort_keys=True), step.result_sha256, step.result_seal, step.packet_sha256,
                {column.name: getattr(event, column.name) for column in Event.__table__.columns})


def change_opening(factory, run_id: str, letter: str, change: str, snapshot: tuple) -> None:
    """Apply ``change`` (a key of SEAT_CHANGES) to seat ``letter``'s opening only."""
    step_id, result, _, _, _, event = snapshot
    edited = json.dumps({**json.loads(result), "attempt_id": "attempt_edited"})
    where = ("id = :step", {"step": step_id})
    if change == "packet":
        with factory.begin() as session:
            session.get(Step, step_id).packet_sha256 = "0" * 64
    elif change == "result undecodable":
        value, parameters = unreadable_json(factory)
        with factory.begin() as session:
            session.execute(text(f"UPDATE steps SET result_json = {value} WHERE id = :step"), {"step": step_id, **parameters})
    elif change == "result nested too deep":
        write_json(factory, "steps", "result_json", *where, TOO_DEEP)
    elif change == "commit digest":
        write_json(factory, "events", "payload", "id = :event", {"event": event["id"]}, json.dumps({**event["payload"], "result_sha256": "0" * 64}))
    else:
        write_json(factory, "steps", "result_json", *where, edited)
        if change == "commit payload without step_id":
            write_json(factory, "events", "payload", "id = :event", {"event": event["id"]},
                       json.dumps({key: value for key, value in event["payload"].items() if key != "step_id"}))
        elif change == "commit event deleted":
            with factory.begin() as session:
                session.execute(text("DELETE FROM events WHERE id = :event"), {"event": event["id"]})


def restore_opening(factory, snapshot: tuple) -> None:
    step_id, result, digest, seal, packet, event = snapshot
    write_json(factory, "steps", "result_json", "id = :step", {"step": step_id}, result)
    with factory.begin() as session:
        step = session.get(Step, step_id)
        step.result_sha256, step.result_seal, step.packet_sha256 = digest, seal, packet
        if session.get(Event, event["id"]) is None:
            session.add(Event(**event))
        else:
            session.get(Event, event["id"]).payload = event["payload"]


def compiled(factory, run_id: str) -> str:
    """What compile_board gives for the run: "compiled", or the name of the error it raises."""
    from round_robin.orchestration import council
    from round_robin.orchestration.council_store import CouncilRunState
    with factory() as session:
        try:
            council.compile_board(session, CouncilRunState.load(session, session.get(Run, run_id)))
        except Exception as error:  # noqa: BLE001 - the test records which error each change gives
            return type(error).__name__
    return "compiled"


#: Each change the test of the openings' checks below makes to one seat's opening, and whether it is SQLite's only: the
#: saved result edited (its attempt ID), the packet hash, the saved result undecodable (meeting_support.unreadable_json) or
#: nested too deep (SQLite stores TOO_DEEP as text), the digest its content.committed event carries, and the saved result
#: edited with that event's payload lacking its step_id or with the event deleted.
SEAT_CHANGES = {"saved result edited": False, "packet": False, "result undecodable": False, "result nested too deep": True, "commit digest": False,
                "commit payload without step_id": False, "commit event deleted": False}


def unranked_texts() -> dict:
    """The scripted seats' openings on the sample brief, each ranking nothing the decision holds: three succeeded openings
    with no position, so the meeting fails with no voter (insufficient_openings) and its report still names all three."""
    from backend.tests.council.meeting_support import frame_and_pack
    from round_robin.deliberation.packets import NEUTRAL
    from round_robin.deliberation.simulator import ScriptedSeat
    frame, pack = frame_and_pack()
    return {letter: json.dumps({**json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL)), "ranking": ["Something else entirely"],
                                "p_best": []}) for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}


@pins("board-checks-seal", "board-checks-packet", "route-refusals-503", "adr-council-routes-503", "decision-route-checks", "council-reader-checks",
      "council-reader-contributions", "report-readiness-unreadable")
def test_each_openings_seal_packet_saved_result_and_commit_event_are_checked_whichever_seat_alone_fails_them(app, monkeypatch):
    from backend.tests.council.meeting_support import answers
    factory = app.state.session_factory
    sqlite = factory.kw["bind"].dialect.name == "sqlite"
    clock(monkeypatch, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    found = {}
    with TestClient(app) as client:
        meetings = {"completed": start(client)}
        drain(factory, registry(scripts("BBA")))
        meetings["failed"] = start(client)
        drain(factory, answers(unranked_texts()))
        for outcome, run in meetings.items():
            content = newest(factory, run["id"])
            readiness = content["decision"]["readiness"]
            found[(outcome, "unchanged")] = (content["execution_status"], len(content["computed_from_step_ids"]), compiled(factory, run["id"]),
                                             answer(client.get(f"/api/runs/{run['id']}/board"))[:3], answer(client.get(f"/api/runs/{run['id']}/decision"))[:3],
                                             client.get(f"/api/runs/{run['id']}").json()["readiness"])
            for letter in "ABC":
                for change, sqlite_only in SEAT_CHANGES.items():
                    if sqlite_only and not sqlite:
                        continue
                    before = opening_snapshot(factory, run["id"], letter)
                    change_opening(factory, run["id"], letter, change, before)
                    shown = client.get(f"/api/runs/{run['id']}").json()["readiness"]
                    found[(outcome, letter, change)] = (compiled(factory, run["id"]), answer(client.get(f"/api/runs/{run['id']}/board"))[:3],
                                                        answer(client.get(f"/api/runs/{run['id']}/decision"))[:3], "kept" if shown == readiness else shown)
                    restore_opening(factory, before)
                    assert opening_snapshot(factory, run["id"], letter) == before, (outcome, letter, change)
            assert (compiled(factory, run["id"]), answer(client.get(f"/api/runs/{run['id']}/decision"))[0]) == ("compiled", 200)
    ok, unreadable = (200, None, None), (503, "saved_result_unavailable", "read")
    # The seal binds the saved result and its journal event, not the packet hash (reports/integrity.py _step_message): an
    # edited packet fails the Board's check and leaves the decision readable.
    # The run view shows no readiness wherever the decision route refuses the report ("kept": the report's own).
    meaning = {"saved result edited": ("IntegrityFailure", unreadable, unreadable, None), "packet": ("CouncilStateError", unreadable, ok, "kept"),
               "result undecodable": ("SavedStateUnreadable", unreadable, unreadable, None),
               "result nested too deep": ("SavedStateUnreadable", unreadable, unreadable, None),
               "commit digest": ("IntegrityFailure", unreadable, unreadable, None),
               "commit payload without step_id": ("IntegrityFailure", unreadable, unreadable, None),
               "commit event deleted": ("IntegrityFailure", unreadable, unreadable, None)}
    expected = {("completed", "unchanged"): ("completed", 3, "compiled", ok, ok, "conditional"), ("failed", "unchanged"): ("failed", 3, "compiled", ok, ok, "insufficient_evidence")}
    expected.update({(outcome, letter, change): meaning[change] for outcome in ("completed", "failed") for letter in "ABC" for change, sqlite_only in SEAT_CHANGES.items()
                     if sqlite or not sqlite_only})
    assert found == expected and len(found) == (44 if sqlite else 38)


# --- each stored JSON column a council route reads (rd-7 round 6) ---------------------------------------------------------

#: Each stored column of a published council meeting that the decision route, the Board route or the run view reads, with
#: the condition that picks its row (``:commit`` is seat B's content.committed event, ``:model`` one of the run's model
#: operations) and the JSON it holds ("text" for a column that holds no JSON).
COLUMNS = {
    "frames.facts": ("frames", "facts", "run_id = :run", "list"),
    "frames.unknowns": ("frames", "unknowns", "run_id = :run", "list"),
    "frame_options.quote_lines": ("frame_options", "quote_lines", "run_id = :run AND option_id = 'O2'", "dict"),
    "cells.handles": ("cells", "handles", "run_id = :run AND seat_id = 'B' AND option_id = 'O1' AND criterion_id = 'K3'", "list"),
    "decisions.computed_from_step_ids": ("decisions", "computed_from_step_ids", "run_id = :run", "list"),
    "decisions.board_sha256": ("decisions", "board_sha256", "run_id = :run", "text"),
    "events.payload (content.committed)": ("events", "payload", "run_id = :run AND sequence = :commit", "dict"),
    "events.payload (report.published)": ("events", "payload", "run_id = :run AND event_type = 'report.published'", "dict"),
    "report_versions.content": ("report_versions", "content", "run_id = :run", "dict"),
    "budget_operations.metadata_json (finish hold)": ("budget_operations", "metadata_json", "run_id = :run AND kind = 'finish_hold'", "dict"),
    "budget_operations.metadata_json (model)": ("budget_operations", "metadata_json", "id = :model", "dict"),
    "steps.result_json": ("steps", "result_json", "run_id = :run AND role_slot_id = 'B'", "dict"),
}
#: The key a reader of each dict column uses, given a value of the wrong type.
WRONG_KEY = {"frame_options.quote_lines": ("cost_lines", 5), "events.payload (content.committed)": ("step_id", 5),
             "events.payload (report.published)": ("content_sha256", 5), "report_versions.content": ("decision", 5),
             "budget_operations.metadata_json (finish hold)": ("model_call", "yes"), "budget_operations.metadata_json (model)": ("model_call", "yes"),
             "steps.result_json": ("contribution", 5)}


def damages(column: str, kind: str, sqlite: bool, original: object) -> dict:
    """Each damage of ``column`` as the text the database stores: on SQLite, which stores JSON as text, text cut short and
    TOO_DEEP are two damages, and the texts NaN, Infinity and 1e400 are damages on SQLite only; on PostgreSQL, whose JSON
    columns hold only valid JSON, the undecodable damage is TOO_DEEP (meeting_support.unreadable_json)."""
    if kind == "text":
        return {"edited text": "f" * 64}
    found = {"undecodable": "{" if sqlite else TOO_DEEP, "a number": "5", "null": "null", "text": '"x"', "the wrong container": "{}" if kind == "list" else "[]",
             "over-sized values": json.dumps(list(range(100_001)) if kind == "list" else {"items": list(range(100_001))}),
             "an over-sized text": json.dumps(["x" * 1_000_001] if kind == "list" else {"text": "x" * 1_000_001})}
    if sqlite:
        found.update({"nested too deep": TOO_DEEP, "NaN": "NaN", "Infinity": "Infinity", "1e400": "1e400"})
    if column in WRONG_KEY:
        key, value = WRONG_KEY[column]
        found["a key of the wrong type"] = json.dumps({**original, key: value})
    return found


def stored_text(factory, table: str, column: str, where: str, parameters: dict) -> str:
    with factory() as session:
        value = session.execute(text(f"SELECT {column} FROM {table} WHERE {where}"), parameters).scalar_one()
    return value if isinstance(value, str) else json.dumps(value)


def read_routes(client, run_id: str) -> tuple:
    """GET .../decision and GET .../board (status and error code) and GET run (status and readiness), each as
    ("raised", the error's name) when the request raises (the app has no catch-all handler)."""
    found = []
    for suffix in ("/decision", "/board", ""):
        try:
            response = client.get(f"/api/runs/{run_id}{suffix}")
        except Exception as error:  # noqa: BLE001 - the test records which error a request raises
            found.append(("raised", type(error).__name__))
            continue
        body = response.json()
        found.append((response.status_code, body.get("readiness") if suffix == "" and response.status_code == 200
                      else body.get("error", {}).get("code") if response.status_code >= 400 else None))
    return tuple(found)


@pins("route-refusals-503", "adr-council-routes-503", "report-readiness-unreadable", "board-view", "current-report-ledger")
def test_the_council_routes_answer_each_listed_damage_of_a_stored_column_as_their_docstring_states(app, monkeypatch):
    factory = app.state.session_factory
    sqlite = factory.kw["bind"].dialect.name == "sqlite"
    clock(monkeypatch, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    found, slowest = {}, 0.0
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        legacy = start(client, council=False)
        drain(factory, registry(scripts("BBA")))
        with factory() as session:
            seat_b = session.scalar(select(Step.id).where(Step.run_id == run["id"], Step.role_slot_id == "B"))
            parameters = {"run": run["id"], "commit": commit_event(session, run["id"], seat_b).sequence,
                          "model": session.scalar(select(BudgetOperation.id).where(BudgetOperation.run_id == run["id"], BudgetOperation.kind == "model").limit(1))}
        bodies = {route: client.get(f"/api/runs/{run['id']}/{route}").json() for route in ("decision", "board")}
        unchanged = read_routes(client, run["id"])
        for column, (table, name, where, kind) in COLUMNS.items():
            original = stored_text(factory, table, name, where, parameters)
            for damage, value in damages(column, kind, sqlite, json.loads(original) if kind != "text" else original).items():
                if kind == "text":
                    with factory.begin() as session:
                        session.execute(text(f"UPDATE {table} SET {name} = :value WHERE {where}"), {**parameters, "value": value})
                else:
                    write_json(factory, table, name, where, parameters, value)
                began = monotonic()
                found[(column, damage)] = read_routes(client, run["id"])
                slowest = max(slowest, monotonic() - began) if "over-sized" in damage else slowest
                if column == "decisions.board_sha256":
                    view = client.get(f"/api/runs/{run['id']}/board").json()
                    found[(column, damage)] += ((view["board_sha256"], view["decision_board_sha256"]) == (bodies["board"]["board_sha256"], value),)
                if (column, damage) == ("cells.handles", "text"):
                    view = client.get(f"/api/runs/{run['id']}/board").json()
                    found[(column, damage)] += (view["board_sha256"] != view["decision_board_sha256"],)
                if column == "budget_operations.metadata_json (finish hold)" and damage in ("undecodable", "nested too deep"):
                    # The legacy twin's view answers the same damage of its own finish hold the same way (a pre-existing limit).
                    twin = {"run": legacy["id"], "commit": 0, "model": ""}
                    legacy_original = stored_text(factory, table, name, where, twin)
                    write_json(factory, table, name, where, twin, value)
                    found[(column, damage)] += (read_routes(client, legacy["id"])[2],)
                    write_json(factory, table, name, where, twin, legacy_original)
                if kind == "text":
                    with factory.begin() as session:
                        session.execute(text(f"UPDATE {table} SET {name} = :value WHERE {where}"), {**parameters, "value": original})
                else:
                    write_json(factory, table, name, where, parameters, original)
                assert (stored_text(factory, table, name, where, parameters), read_routes(client, run["id"])) == (original, unchanged), (column, damage)
                assert {route: client.get(f"/api/runs/{run['id']}/{route}").json() for route in ("decision", "board")} == bodies, (column, damage)
    ok, unreadable, ledger = (200, None), (503, "saved_result_unavailable"), (503, "ledger_integrity_failed")
    kept, cleared = (200, "conditional"), (200, None)
    # By column: what each damage gives, unless except_ names the damage. The decision route reads the run's ledger and
    # its sealed report version, its journal and the contributions the report names (reports/read_adapters.py), never the
    # council tables; the Board route reads the council tables, the openings and their journal events
    # (orchestration/council.py board_view), never the report or the ledger; the run view reads the ledger and the report.
    by_column = {"frames.facts": (ok, unreadable, kept), "frames.unknowns": (ok, unreadable, kept), "frame_options.quote_lines": (ok, unreadable, kept),
                 # Text where the handles were decodes and is shown as one handle; the cells hold no seal, and the Board's hash
                 # then differs from the one the decision recorded. Each other damage fails to decode or to build the cells.
                 "cells.handles": (ok, unreadable, kept),
                 # board_view reads only whether the decision row exists and its board_sha256; load reads the row.
                 "decisions.computed_from_step_ids": (ok, ok, kept),
                 # The decisions row is not sealed: the Board view shows the hash it holds.
                 "decisions.board_sha256": (ok, ok, kept),
                 "events.payload (content.committed)": (unreadable, unreadable, cleared), "events.payload (report.published)": (unreadable, ok, cleared),
                 "report_versions.content": (unreadable, ok, cleared), "budget_operations.metadata_json (finish hold)": (ledger, ok, cleared),
                 "budget_operations.metadata_json (model)": (ledger, ok, cleared), "steps.result_json": (unreadable, unreadable, cleared)}
    # The run view's ledger read (api/events.py ledger_state) is outside any try, for a legacy run as for a council run:
    # metadata that does not decode raises there (a pre-existing limit), and the legacy twin's view too.
    undecoded = ("raised", "JSONDecodeError") if sqlite else ("raised", "RecursionError")
    except_ = {("cells.handles", "text"): (ok, ok, kept, True), ("decisions.board_sha256", "edited text"): (ok, ok, kept, True),
               ("decisions.computed_from_step_ids", "undecodable"): (ok, unreadable, kept),
               ("decisions.computed_from_step_ids", "nested too deep"): (ok, unreadable, kept)}
    for column in ("budget_operations.metadata_json (finish hold)", "budget_operations.metadata_json (model)"):
        twin = column.endswith("(finish hold)")
        except_[(column, "undecodable")] = (unreadable, ok, undecoded) + ((undecoded,) if twin else ())
        except_[(column, "nested too deep")] = (unreadable, ok, ("raised", "RecursionError")) + ((("raised", "RecursionError"),) if twin else ())
    expected = {key: except_.get(key, by_column[key[0]]) for key in found}
    assert found == expected and len(found) == (129 if sqlite else 85) and set(by_column) == set(COLUMNS)
    assert unchanged == (ok, ok, kept) and slowest < HANG_GUARD_SECONDS


# --- the error types the council routes read as unreadable (rd-7 round 6) ------------------------------------------------

#: The errors api/council_views.py UNREADABLE lists, written here so that a type dropped there is noticed; and two errors
#: outside it, which no council route answers 503.
READ_ERRORS = (ValueError, TypeError, KeyError, AttributeError, RecursionError, SavedStateUnreadable)
OTHER_ERRORS = (ZeroDivisionError, RuntimeError)


def raising(kind: type):
    def read(*arguments, **keywords):
        raise kind("damaged")
    return read


@pins("route-refusals-503", "report-readiness-unreadable", "decision-route-checks")
def test_each_error_type_a_council_route_reads_as_unreadable_answers_503_and_no_other_does(app, monkeypatch):
    from round_robin.api import council_views
    factory = app.state.session_factory
    clock(monkeypatch, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    found = {}
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        for kind in (*READ_ERRORS, *OTHER_ERRORS):
            for read, route in (("board_view", "board"), ("read_council_report", "decision"), ("current_report_row", "decision")):
                with monkeypatch.context() as patch:
                    patch.setattr(council_views, read, raising(kind))
                    try:
                        found[(kind.__name__, read)] = answer(client.get(f"/api/runs/{run['id']}/{route}"))[:3]
                    except Exception as error:  # noqa: BLE001 - TestClient raises what no handler answers
                        found[(kind.__name__, read)] = ("raised", type(error).__name__)
        # The run view reads no readiness from a report that read_council_report refuses, and lets any other error through.
        for kind in (UnreadableReport, RuntimeError):
            with monkeypatch.context() as patch:
                patch.setattr(events, "read_council_report", raising(kind))
                try:
                    response = client.get(f"/api/runs/{run['id']}")
                    found[(kind.__name__, "run view")] = (response.status_code, response.json()["readiness"])
                except Exception as error:  # noqa: BLE001 - TestClient raises what no handler answers
                    found[(kind.__name__, "run view")] = ("raised", type(error).__name__)
        assert answer(client.get(f"/api/runs/{run['id']}/board"))[0] == answer(client.get(f"/api/runs/{run['id']}/decision"))[0] == 200
    reads = ("board_view", "read_council_report", "current_report_row")
    expected = {(kind.__name__, read): (503, "saved_result_unavailable", "read") for kind in READ_ERRORS for read in reads}
    expected.update({(kind.__name__, read): ("raised", kind.__name__) for kind in OTHER_ERRORS for read in reads})
    expected.update({("UnreadableReport", "run view"): (200, None), ("RuntimeError", "run view"): ("raised", "RuntimeError")})
    assert found == expected


# --- the contributions a council report names (rd-7 round 6) --------------------------------------------------------------


@pins("council-reader-contributions", "council-reader-checks", "council-reader-log", "decision-route-checks", "report-readiness-unreadable")
def test_the_decision_reader_refuses_a_report_whose_named_contributions_do_not_verify(app, monkeypatch, caplog):
    factory = app.state.session_factory
    clock(monkeypatch, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    found, logs = {}, {}

    def logged() -> list[str]:
        """What the reader logged of this run since the last call: each reason once, as both reads log it."""
        prefix = f"of run {run['id']} names a contribution that does not verify "
        reasons = [record.getMessage().partition(prefix)[2] for record in caplog.records if prefix in record.getMessage()]
        caplog.clear()
        return sorted(set(reasons))

    with TestClient(app) as client:
        other = start(client)
        drain(factory, registry(scripts("BBA")))
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        named = newest(factory, run["id"])["computed_from_step_ids"]
        with factory() as session:
            others = sorted(session.scalars(select(Step.id).where(Step.run_id == other["id"])))
        cases = {"as published": list(named), "in another order": list(reversed(named)), "two of the three": named[:2], "none": [],
                 "a text": named[0], "a number": 5, "null": None, "a mapping": {step: True for step in named}, "a number among them": [*named[:2], 5],
                 "a number alone": [5],
                 "an ID twice": [*named, named[0]], "another run's step": [*named[:2], others[0]],
                 "another run's steps only": others, "a missing step": [*named[:2], "step_missing"]}
        version = 1
        for label, value in cases.items():
            version += 1
            with factory.begin() as session:
                sealed(session, run["id"], version, {"computed_from_step_ids": value})
            found[label] = (answer(client.get(f"/api/runs/{run['id']}/decision"))[:3], client.get(f"/api/runs/{run['id']}").json()["readiness"])
            logs[label] = logged()
        # A named contribution edited, with its content.committed event's payload left without its step_id, so that the
        # journal names no step for it: the cutoff's check (verify_committed) passes it by, the named one does not. (A str
        # subclass among the IDs cannot be stored: the JSON column gives back plain text; test_council_state.py
        # test_each_exact_type_check_refuses_an_instance_of_a_subclass calls the reader with one.)
        version += 1
        with factory.begin() as session:
            sealed(session, run["id"], version)
        snapshot = opening_snapshot(factory, run["id"], "B")
        assert snapshot[0] in named
        change_opening(factory, run["id"], "B", "commit payload without step_id", snapshot)
        found["a named contribution edited, its commit event naming no step"] = (answer(client.get(f"/api/runs/{run['id']}/decision"))[:3],
                                                                                 client.get(f"/api/runs/{run['id']}").json()["readiness"])
        logs["a named contribution edited, its commit event naming no step"] = logged()
        restore_opening(factory, snapshot)
        # The named step's stored values that do not decode as the reader reads it, its commit event naming no step: text
        # cut short (on PostgreSQL, JSON nested too deep), JSON nested too deep (SQLite) and, on SQLite, a number in its
        # lease's date-and-time column.
        sqlite = factory.kw["bind"].dialect.name == "sqlite"
        value, parameters = unreadable_json(factory)
        damages = {"its saved result undecodable": f"UPDATE steps SET result_json = {value} WHERE id = :step"}
        if sqlite:
            damages.update({"its saved result nested too deep": "UPDATE steps SET result_json = :deep WHERE id = :step",
                            "a number in its lease's time": "UPDATE steps SET lease_expires_at = 5 WHERE id = :step"})
        for label, statement in damages.items():
            change_opening(factory, run["id"], "B", "commit payload without step_id", snapshot)
            with factory.begin() as session:
                session.execute(text(statement), {"step": snapshot[0], "deep": TOO_DEEP, **parameters})
            found[label] = read_both(client, run["id"])
            logs[label] = logged()
            with factory.begin() as session:
                session.execute(text("UPDATE steps SET lease_expires_at = NULL WHERE id = :step"), {"step": snapshot[0]})
            restore_opening(factory, snapshot)
        # Another run's step whose seal names no journal event, as a seal made with no event does (reports/integrity.py
        # seal_step_result): only the run's own steps are read, so it is missing from this run's report.
        with factory.begin() as session:
            foreign = session.get(Step, others[0])
            kept_seal = foreign.result_seal
            integrity.seal_step_result(foreign, event=None)
        version += 1
        with factory.begin() as session:
            sealed(session, run["id"], version, {"computed_from_step_ids": [*named[:2], others[0]]})
        found["another run's step sealed with no event"] = read_both(client, run["id"])
        with factory.begin() as session:
            session.get(Step, others[0]).result_seal = kept_seal
        version += 1
        with factory.begin() as session:
            sealed(session, run["id"], version)
        # The reader's own refusal of each error its check raises, and no other (a stand-in check).
        for kind in (ValueError, TypeError, RecursionError, IntegrityFailure, RuntimeError, ZeroDivisionError):
            with monkeypatch.context() as patch:
                patch.setattr(integrity, "verify_contributions", raising(kind))
                found[f"the check raises {kind.__name__}"] = read_both(client, run["id"])
        found["restored"] = read_both(client, run["id"])
    readable, refused = ((200, None, None), "conditional"), ((503, "saved_result_unavailable", "read"), None)
    expected = {"as published": readable, "in another order": readable, "two of the three": readable, "none": readable, "a text": refused,
                "a number": refused, "null": refused, "a mapping": refused, "a number among them": refused, "a number alone": refused,
                "an ID twice": refused, "another run's step": refused, "another run's steps only": refused, "a missing step": refused,
                "a named contribution edited, its commit event naming no step": refused, "its saved result undecodable": refused,
                "another run's step sealed with no event": refused, "the check raises ValueError": refused, "the check raises TypeError": refused,
                "the check raises RecursionError": refused, "the check raises IntegrityFailure": refused,
                "the check raises RuntimeError": (("raised", "RuntimeError"), ("raised", "RuntimeError")),
                "the check raises ZeroDivisionError": (("raised", "ZeroDivisionError"), ("raised", "ZeroDivisionError")), "restored": readable}
    if sqlite:
        expected.update({"its saved result nested too deep": refused, "a number in its lease's time": refused})
    assert found == expected and len(named) == 3 and len(others) == 3
    # The log says why for a named contribution that does not verify, by the check that failed or the type of the error.
    missing = ["(committed_step_missing)"]
    unread = {"its saved result undecodable": ["(JSONDecodeError)"] if sqlite else ["(RecursionError)"], "its saved result nested too deep": ["(RecursionError)"],
              "a number in its lease's time": ["(TypeError)"]}
    assert {label: reasons for label, reasons in logs.items() if reasons} == {
        "an ID twice": missing, "another run's step": missing, "another run's steps only": missing, "a missing step": missing,
        "a named contribution edited, its commit event naming no step": ["(digest_mismatch)"], **{label: reasons for label, reasons in unread.items() if label in logs}}


@pins("council-reader", "decision-route")
def test_a_report_saved_before_the_decision_record_existed_is_read_as_it_was_published(app, monkeypatch):
    # rd-7's reports have this kind too, and their hash covers three keys: no record_schema, sections or degraded, no
    # conditions in the decision, and minutes of two keys.
    factory = app.state.session_factory
    clock(monkeypatch, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc))
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        first = newest(factory, run["id"])
        with factory.begin() as session:
            sealed(session, run["id"], 2, {"decision": {key: value for key, value in first["decision"].items() if key != "conditions"},
                                           "minutes": {"template": True, "headline": first["minutes"]["headline"]}}, without=("record_schema", "sections", "degraded"))
        read = client.get(f"/api/runs/{run['id']}/decision")
        readiness = client.get(f"/api/runs/{run['id']}").json()["readiness"]
    assert read.status_code == 200 and read.json() == newest(factory, run["id"]) and readiness == "conditional"
    assert set(read.json()) == {"kind", "id", "run_id", "version", "event_cutoff", "simulated", "valuation_date", "valuation_timezone", "execution_status", "stop_reason",
                                "spec", "decision", "record_sha256", "board_sha256", "computed_from_step_ids", "seats", "single_position", "minutes"}


def read_both(client, run_id: str) -> tuple:
    """GET .../decision's status, code and scope, and the run view's readiness; each ("raised", the error's name) when the
    request raises (the app has no catch-all handler)."""
    found = []
    for path in (f"/api/runs/{run_id}/decision", f"/api/runs/{run_id}"):
        try:
            response = client.get(path)
            found.append(answer(response)[:3] if path.endswith("/decision") else response.json()["readiness"])
        except Exception as error:  # noqa: BLE001 - the test records which error a request raises
            found.append(("raised", type(error).__name__))
    return tuple(found)
