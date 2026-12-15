"""Test support: seal saved state that a test builds or alters directly (reports/integrity.py; docs/adr/0012).

Every saved report version and committed contribution is sealed by the code that publishes or commits it, and every
read checks the seal first. A test that inserts a report row or a contribution by hand, or deliberately alters one to
exercise a deeper check (a reference, an identity, the journal), calls ``reseal`` afterwards: it seals the rows as they
now stand, exactly as the upgrade's backfill seals rows saved before seals existed, and keeps a journal event that
carries a digest consistent with it. A test about tamper detection itself never calls it.
"""

from __future__ import annotations

from sqlalchemy import select

from round_robin.database.models import Event, ReportVersion, Step
from round_robin.reports import integrity


def _named(session, run_id: str, kinds, key: str) -> dict:
    """Each record's one journal event (the first, if a test saved several or an invalid one)."""
    found = {}
    for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(kinds)).order_by(Event.sequence)):
        name = event.payload.get(key) if isinstance(event.payload, dict) else None
        if isinstance(name, str):
            found.setdefault(name, event)
    return found


def _rechain(event, key: str, value: str) -> None:
    if event is not None and isinstance(event.payload, dict) and key in event.payload and event.payload[key] != value:
        event.payload = {**event.payload, key: value}


def reseal(session, run_id: str | None = None) -> None:
    """Seal every committed contribution and saved report version (of one run, or of all) as they now stand."""
    session.flush()
    steps = select(Step).where(Step.result_json.is_not(None))
    reports = select(ReportVersion)
    if run_id is not None:
        steps, reports = steps.where(Step.run_id == run_id), reports.where(ReportVersion.run_id == run_id)
    commits, publications = {}, {}
    for step in session.scalars(steps):
        if step.run_id not in commits:
            commits[step.run_id] = _named(session, step.run_id, (integrity.COMMIT_EVENT,), "step_id")
        event = commits[step.run_id].get(step.id)
        step.result_sha256 = integrity.digest(step.result_json)
        _rechain(event, "result_sha256", step.result_sha256)
        integrity.seal_step_result(step, event=event)
    for row in session.scalars(reports):
        if row.run_id not in publications:
            publications[row.run_id] = _named(session, row.run_id, integrity.PUBLICATION_EVENTS, "report_id")
        event = publications[row.run_id].get(row.id)
        row.content_sha256 = integrity.digest(row.content)
        _rechain(event, "content_sha256", row.content_sha256)
        integrity.seal_report_version(session, row, event=event)
    session.flush()


def reseal_all(factory, run_id: str | None = None) -> None:
    """``reseal`` in its own transaction."""
    with factory.begin() as session:
        reseal(session, run_id)


def seal_stand_in(session, row):
    """Seal a stand-in report row (any object with a saved row's attributes) as a saved one is sealed."""
    row.content_sha256 = integrity.digest(row.content)
    integrity.seal_report_version(session, row, event=None)
    return row
