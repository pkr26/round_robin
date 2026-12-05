"""Fixtures for reports from before publication authentication."""

from sqlalchemy import select

from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.database.record_integrity import legacy_record_mac, set_integrity_start


def mark_existing_records_pre_cutover(session, run):
    """Authenticate the historical payloads present at the fixture's simulated upgrade."""
    set_integrity_start(session, run, run.event_sequence + 1)
    for report in session.scalars(select(ReportVersion).where(
        ReportVersion.run_id == run.id, ReportVersion.content_sha256.is_(None),
    )):
        report.content_mac = legacy_record_mac(session, run, report)
    for step in session.scalars(select(Step).where(
        Step.run_id == run.id, Step.status == "succeeded", Step.result_sha256.is_(None),
    )):
        if step.result_json is not None:
            step.result_mac = legacy_record_mac(session, run, step)


def mark_report_pre_cutover(session, report):
    """Recreate the report and publication fields found by a schema upgrade."""
    run = session.get(Run, report.run_id)
    publication = session.scalars(select(Event).where(
        Event.run_id == run.id, Event.sequence == report.event_cutoff,
        Event.event_type.in_(("report.published", "report.reassessed")),
    )).one()
    assert publication.payload["content_sha256"] == report.content_sha256
    publication.payload = {key: value for key, value in publication.payload.items() if key != "content_sha256"}
    report.content_sha256 = None
    mark_existing_records_pre_cutover(session, run)
