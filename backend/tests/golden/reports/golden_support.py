"""Shared by the golden report builder and its tests (README.md in this folder).

A golden database is every row of a small deployment, written as JSON by build_golden_reports.py from meetings that
today's code ran and published. ``load`` puts the rows back into a fresh SQLite database at today's schema,
``saved_before_seals`` gives a row as the code before seals saved it (for the upgrade tests), ``renders`` reads each
saved report through the product's own routes (the report, its exports and the text of its PDF), and ``policy_drift``
applies the audit kit's "release N+1" (a changed readiness rule, an extra objection opening and the status quo treated
as a baseline), the rule changes that made saved reports unreadable before fix #17.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
from uuid import uuid4

from sqlalchemy import DateTime, create_engine, select
from sqlalchemy.orm import sessionmaker

#: The private key these fixtures' seals were made with; the tests and the builder both use it (reports/integrity.py).
GOLDEN_KEY = "golden-reports-private-key-0123456789abcdef"
HERE = Path(__file__).resolve().parent
DATABASES = HERE / "databases"
EXPECTED = HERE / "expected"
EVIDENCE_COPIES = HERE / "evidence-2026-11-16"
#: The kit's rule changes, applied one at a time and together.
DRIFTS = ("none", "readiness", "openings", "cost_ranking", "release_n_plus_1")


def _tables():
    import round_robin.database.claim_models  # noqa: F401 - registers every table before sorting
    import round_robin.database.visual_models  # noqa: F401
    from round_robin.database.models import Base
    return Base.metadata.sorted_tables


def dump(factory) -> dict:
    """Every row of the database, in dependency order, with timestamps as ISO text."""
    tables = {}
    with factory() as session:
        for table in _tables():
            rows = []
            for row in session.execute(select(table).order_by(*table.primary_key.columns)).mappings():
                rows.append({key: (value.isoformat() if isinstance(value, datetime) else value) for key, value in row.items()})
            if rows:
                tables[table.name] = rows
    return tables


def load(fixture: dict, directory: Path):
    """A fresh SQLite database at today's schema holding the fixture's rows; returns its session factory."""
    from round_robin.database.models import Base
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{directory / 'golden.sqlite'}", connect_args={"check_same_thread": False})
    _tables()
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    factory.configure(info={"artifact_directory": directory / "artifacts", "durability_control_directory": directory / "control"})
    with engine.begin() as connection:
        for table in _tables():
            rows = fixture["tables"].get(table.name, [])
            if not rows:
                continue
            stamps = {column.name for column in table.columns if isinstance(column.type, DateTime)}
            # A column the fixture holds that this schema does not have is left out, so the same fixtures also load into
            # an older checkout (the parent commit, to show the defect); every column today's schema has is in them.
            connection.execute(table.insert(), [{key: (datetime.fromisoformat(value) if key in stamps and value is not None else value)
                                                 for key, value in row.items() if key in table.columns} for row in rows])
    return factory


def saved_before_seals(row: dict, table) -> dict:
    """A fixture row as the code before reports were sealed saved it, for ``table`` reflected at that schema (revision
    e7209a4f361c): only that table's columns, timestamps as UTC datetimes, and no digests in the journal's events."""
    values = {key: value for key, value in row.items() if key in table.columns}
    for key, value in list(values.items()):
        if isinstance(table.columns[key].type, DateTime) and isinstance(value, str):
            stamp = datetime.fromisoformat(value)
            values[key] = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    if table.name == "events" and isinstance(values.get("payload"), dict):
        values["payload"] = {key: item for key, item in values["payload"].items() if key not in {"content_sha256", "result_sha256"}}
    return values


def client(factory, directory: Path, owner: str):
    """The real app over the golden database, signed in as ``owner``."""
    from fastapi.testclient import TestClient
    from round_robin.api.auth import require_owner
    from round_robin.app import create_app
    from round_robin.configuration import Settings
    settings = replace(Settings(), artifact_directory=directory / "private", durability_control_directory=directory / "durability-control")
    app = create_app(str(factory.kw["bind"].url), settings=settings)
    app.dependency_overrides[require_owner] = lambda: owner
    return TestClient(app, raise_server_exceptions=False)


def pdf_text(content: bytes) -> str:
    from pypdf import PdfReader
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(content)).pages)


def export(client, run_id: str, report_id: str, format_name: str) -> bytes:
    response = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": format_name})
    assert response.status_code == 200 and response.json()["status"] == "ready", (format_name, response.status_code, response.text)
    download = client.get(response.json()["download_url"])
    assert download.status_code == 200, download.text
    return download.content


def renders(client, factory, run_id: str) -> dict[str, bytes]:
    """What an owner reads of each saved report of a run: every version's report body, and the latest one's exports."""
    from round_robin.database.models import ReportVersion
    with factory() as session:
        versions = [(row.version, row.id) for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version))]
    found = {}
    for version, _ in versions:
        response = client.get(f"/api/runs/{run_id}/reports/{version}")
        assert response.status_code == 200, (version, response.status_code, response.text)
        found[f"report-v{version}.json"] = response.content
    latest = versions[-1][1]
    found["export.json"] = export(client, run_id, latest, "json")
    found["export.md"] = export(client, run_id, latest, "markdown")
    found["export-pdf.txt"] = pdf_text(export(client, run_id, latest, "pdf")).encode("utf-8")
    return found


def stricter_readiness(original):
    """probe_11_policy_coupling.py: an unverified essential dependency now yields insufficient_evidence."""
    def derive_readiness(**options):
        derived, reasons = original(**options)
        if derived == "conditional" and any(item.status == "unverified" for item in options["dependencies"]):
            return "insufficient_evidence", ["An essential dependency is unverified."]
        return derived, reasons
    return derive_readiness


def extra_openings(original):
    """probe_policy_drift.py scenario B and claims-discussion-5's recommendation: adviser dissent opens a material
    obligation, and every contribution opens one more obligation that no earlier rule opened."""
    from round_robin.research.discussion import _issue_id

    def openings(run, step, output):
        for item in original(run, step, output):
            yield {**item, "severity": "material"} if item["origin"] == "dissent" else item
        yield {"id": _issue_id(run.id, step.id, "dissent", "release-n-plus-1"), "concern": "Release N+1 opens a review obligation for every contribution.",
               "severity": "minor", "origin": "dissent"}
    return openings


def status_quo_baseline(original):
    """probe_policy_drift.py scenario A and e2e-dynamic-run-2's recommendation: the status quo is a baseline, not a contender."""
    def cost_comparison(required, comparisons):
        return original(required, [row for row in comparisons if row.get("role") != "status_quo"])
    return cost_comparison


def policy_drift(patch, drift: str) -> None:
    """Install one of DRIFTS with ``patch(target, name, value)`` (pytest's monkeypatch.setattr, or the chaos runner's)."""
    from round_robin.orchestration import reporting
    from round_robin.reports import insights, readiness
    from round_robin.research import discussion
    if drift in {"readiness", "release_n_plus_1"}:
        changed = stricter_readiness(readiness.derive_readiness)
        patch(readiness, "derive_readiness", changed)
        patch(reporting, "derive_readiness", changed)
    if drift in {"openings", "release_n_plus_1"}:
        patch(discussion, "_openings", extra_openings(discussion._openings))
    if drift in {"cost_ranking", "release_n_plus_1"}:
        patch(insights, "cost_comparison", status_quo_baseline(insights.cost_comparison))


def evidence_manifest() -> dict:
    return json.loads((EVIDENCE_COPIES / "MANIFEST.json").read_text(encoding="utf-8"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()
