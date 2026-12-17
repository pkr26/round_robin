"""Golden historical reports must stay readable and render byte for byte as they did (exports-read-adapters-3, fix #17).

Each golden database holds reports that the code of x-exports-read-adapters-3 published (README.md in this folder).
Under the audit kit's rule changes, one at a time and together, every saved report still opens through the report,
version, snapshot and calculation routes, its run route shows its readiness, it exports in every format exactly as it
was pinned, and the golden parent keeps its comparison in a new follow-up; with every rule change together, a golden
report still accepts a new owner attestation. The 2026-11-16 reports of docs/evidence are kept here as byte copies and
must stay readable and render as pinned too. A database saved before reports were sealed upgrades through the
migration's backfill and reads the same.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from golden_support import (DATABASES, DRIFTS, EVIDENCE_COPIES, EXPECTED, GOLDEN_KEY, client, evidence_manifest, load, pdf_text,
                            policy_drift, renders, sha256)
from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.reports.exports import render_saved_report
from round_robin.schemas.runtime import RuntimeDecisionReport

CASES = sorted(path.stem for path in DATABASES.glob("*.json"))
MIGRATION = Path(__file__).resolve().parents[4] / "backend" / "migrations" / "versions" / "6682d49e23b1_seal_saved_reports_and_contributions.py"


@pytest.fixture(autouse=True)
def golden_key(monkeypatch):
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", GOLDEN_KEY)


def fixture(case: str) -> dict:
    return json.loads((DATABASES / f"{case}.json").read_text(encoding="utf-8"))


def pinned(case: str, run_id: str) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted((EXPECTED / case / run_id).iterdir())}


def latest_report(factory, run_id: str) -> ReportVersion:
    with factory() as session:
        return session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))


def columns_at(revision: str, directory: Path) -> dict[str, set[str]]:
    """Each table's columns at an Alembic revision: the schema a golden database was built with."""
    from alembic import command
    from sqlalchemy import create_engine, inspect
    from round_robin.operations.recovery import alembic_config
    directory.mkdir(parents=True)
    url = f"sqlite:///{directory / 'schema.sqlite'}"
    command.upgrade(alembic_config(url), revision)
    engine = create_engine(url)
    try:
        inspector = inspect(engine)
        return {name: {column["name"] for column in inspector.get_columns(name)} for name in inspector.get_table_names()}
    finally:
        engine.dispose()


def test_the_golden_fixtures_are_complete(tmp_path):
    import round_robin.database.claim_models  # noqa: F401
    import round_robin.database.visual_models  # noqa: F401
    from round_robin.database.models import Base
    assert CASES == ["attested-live", "objections", "status-quo-follow-up"]
    schemas = {}
    for case in CASES:
        built = fixture(case)
        revision = built["schema_revision"]
        if revision not in schemas:
            schemas[revision] = columns_at(revision, tmp_path / revision)
        for name, rows in built["tables"].items():
            # Every row holds exactly the columns its table had at the revision the fixture was built at, and today's
            # schema still has each of them, so the loader drops nothing (golden_support.load). A column added since then
            # takes its default when the rows load, so it must be nullable or have one.
            built_with, today = schemas[revision][name], Base.metadata.tables[name].columns
            assert all(set(row) == built_with for row in rows), (case, name)
            assert built_with <= set(today.keys()), (case, name, built_with - set(today.keys()))
            assert all(column.nullable or column.default is not None or column.server_default is not None
                       for column in today if column.name not in built_with), (case, name)
        assert built["runs"] and {run["run_id"] for run in built["runs"]} == {path.name for path in (EXPECTED / case).iterdir()}
        for run in built["runs"]:
            files = pinned(case, run["run_id"])
            assert {name for name in files} >= {"report-v1.json", "export.json", "export.md", "export-pdf.txt"}
            # Each run's latest report states a readiness that the run route shows whatever the date, so the readiness
            # check of test_a_golden_report_stays_readable_and_renders_byte_identically always compares a value.
            latest = max((name for name in files if name.startswith("report-v")), key=lambda name: int(name[len("report-v"):-len(".json")]))
            assert json.loads(files[latest])["readiness"] in {"conditional", "insufficient_evidence"}, (case, run["run_id"], latest)


@pytest.mark.parametrize("drift", DRIFTS)
@pytest.mark.parametrize("case", CASES)
def test_a_golden_report_stays_readable_and_renders_byte_identically(case, drift, tmp_path, monkeypatch):
    built = fixture(case)
    factory = load(built, tmp_path / "db")
    policy_drift(monkeypatch.setattr, drift)
    with client(factory, tmp_path, built["runs"][0]["owner_id"]) as reader:
        for run in built["runs"]:
            run_id = run["run_id"]
            assert renders(reader, factory, run_id) == pinned(case, run_id), (case, drift, run_id)
            latest = json.loads(pinned(case, run_id)[f"report-v{latest_report(factory, run_id).version}.json"])
            current = reader.get(f"/api/runs/{run_id}/report")
            snapshot = reader.get(f"/api/runs/{run_id}/snapshot")
            assert current.status_code == 200 and current.json() == latest, current.text
            assert snapshot.status_code == 200 and snapshot.json()["report"] == latest, snapshot.text
            # The run route shows the saved report's readiness (the audit's symptom was 'readiness null' there).
            view = reader.get(f"/api/runs/{run_id}")
            assert view.status_code == 200 and view.json()["readiness"] == latest["readiness"], view.text
            for calculation in latest["calculations"]:
                found = reader.get(f"/api/runs/{run_id}/calculations/{calculation['id']}", params={"report_id": latest["id"]})
                assert found.status_code == 200 and found.json()["output"] == calculation["output"], found.text


@pytest.mark.parametrize("drift", ["none", "release_n_plus_1"])
@pytest.mark.parametrize("case", CASES)
def test_an_owner_can_still_attest_a_golden_report_after_the_rule_change(case, drift, tmp_path, monkeypatch):
    built = fixture(case)
    factory = load(built, tmp_path / "db")
    policy_drift(monkeypatch.setattr, drift)
    run_id = built["runs"][-1]["run_id"]
    before = latest_report(factory, run_id).version
    with client(factory, tmp_path, built["runs"][-1]["owner_id"]) as owner:
        view = owner.get(f"/api/runs/{run_id}/assessments")
        assert view.status_code == 200, view.text
        target = next(item for item in view.json()["targets"] if item["target_type"] == "option_costs" and item["reference_ids"])
        attested = owner.post(f"/api/runs/{run_id}/assessments", json={
            "command_id": str(uuid4()), "expected_run_version": view.json()["run_version"], "target_type": "option_costs",
            "option_id": target["option_id"], "requirement_id": None, "target_hash": target["target_hash"],
            "reference_ids": target["reference_ids"], "result": "supported", "valid_until": None,
            "attestation": "I checked every entered cost line against the supplier's own quote."})
        assert attested.status_code == 201, attested.text
        assert attested.json()["report_version"] == before + 1
        current = owner.get(f"/api/runs/{run_id}/report")
        assert current.status_code == 200 and current.json()["version"] == before + 1, current.text
        # The earlier versions read exactly as before.
        for version in range(1, before + 1):
            assert owner.get(f"/api/runs/{run_id}/reports/{version}").content == pinned(case, run_id)[f"report-v{version}.json"]


@pytest.mark.parametrize("drift", DRIFTS)
def test_a_follow_up_keeps_its_golden_parent_comparison_after_the_rule_change(drift, tmp_path, monkeypatch):
    from test_orchestration import drain
    built = fixture("status-quo-follow-up")
    factory = load(built, tmp_path / "db")
    policy_drift(monkeypatch.setattr, drift)
    parent = built["runs"][0]["run_id"]
    parent_report = latest_report(factory, parent)
    with factory() as session:
        meeting_id = session.get(Run, parent).meeting_id
    with client(factory, tmp_path, built["runs"][0]["owner_id"]) as owner:
        draft = owner.get(f"/api/meetings/{meeting_id}/draft").json()
        linked = owner.post(f"/api/meetings/{meeting_id}/follow-ups", json={"command_id": str(uuid4()), "parent_run_id": parent,
                                                                           "expected_draft_revision": draft["revision"], "brief": {**draft["brief"], "budget": "2800"}})
        assert linked.status_code == 201, linked.text
        quote = owner.post(f"/api/meetings/{meeting_id}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": linked.json()["draft_revision"], "mode": "simulated"})
        assert quote.status_code == 200, quote.text
        child = owner.post(f"/api/meetings/{meeting_id}/runs", json={"command_id": str(uuid4()), "preflight_id": quote.json()["id"],
                                                                     "expected_draft_revision": linked.json()["draft_revision"]})
        assert child.status_code == 202, child.text
        drain(factory)
        report = owner.get(f"/api/runs/{child.json()['id']}/report")
    assert report.status_code == 200, report.text
    assert report.json()["parent_report_id"] == parent_report.id
    assert not any("prior report is unavailable" in item for item in report.json()["change_summary"]), report.json()["change_summary"]


@pytest.mark.parametrize("drift", DRIFTS)
@pytest.mark.parametrize("name", sorted(evidence_manifest()["reports"]))
def test_a_2026_11_16_report_stays_readable_and_renders_as_pinned(name, drift, monkeypatch):
    manifest = evidence_manifest()
    path = EVIDENCE_COPIES / name
    assert sha256(path) == manifest["reports"][name], "the copy no longer holds the bytes docs/evidence recorded"
    policy_drift(monkeypatch.setattr, drift)
    body = json.loads(path.read_bytes())
    report = RuntimeDecisionReport.model_validate(body, context={"run_id": body["run_id"], "allowed_evidence_ids": body["evidence_ids"],
                                                                 "allowed_contribution_ids": body["contribution_ids"]}).model_dump(mode="json")
    expected = EXPECTED / "evidence-2026-11-16" / name.removesuffix(".json")
    assert render_saved_report(report, "json", title=manifest["title"])[0] == (expected / "export.json").read_bytes()
    assert render_saved_report(report, "markdown", title=manifest["title"])[0] == (expected / "export.md").read_bytes()
    assert pdf_text(render_saved_report(report, "pdf", title=manifest["title"])[0]).encode("utf-8") == (expected / "export-pdf.txt").read_bytes()


def _migration():
    spec = importlib.util.spec_from_file_location("seal_saved_reports_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("case", CASES)
def test_a_golden_database_saved_before_seals_upgrades_and_reads_the_same(case, tmp_path):
    """The owner's upgrade: rows saved before this change carry no seal and their events no digest. The migration's
    backfill seals them as they are, once, and every report then reads and renders exactly as pinned."""
    built = fixture(case)
    factory = load(built, tmp_path / "db")
    with factory.begin() as session:
        session.execute(update(ReportVersion).values(content_sha256=None, content_seal=None))
        session.execute(update(Step).values(result_sha256=None, result_seal=None))
        for event in session.scalars(select(Event).where(Event.event_type.in_(["report.published", "report.reassessed", "content.committed"]))):
            event.payload = {key: value for key, value in event.payload.items() if key not in {"content_sha256", "result_sha256"}}
    with client(factory, tmp_path, built["runs"][0]["owner_id"]) as reader:
        unsealed = reader.get(f"/api/runs/{built['runs'][0]['run_id']}/report")
        assert unsealed.status_code == 503, "an unsealed report is never read as authentic"
        with factory.kw["bind"].begin() as connection:
            sealed = _migration().backfill(connection)
        with factory() as session:
            assert sealed == {"report_versions": len(list(session.scalars(select(ReportVersion.id)))),
                              "steps": len(list(session.scalars(select(Step.id).where(Step.result_json.is_not(None)))))}
        with factory.kw["bind"].begin() as connection:
            assert _migration().backfill(connection) == {"report_versions": 0, "steps": 0}, "the backfill runs once"
        for run in built["runs"]:
            assert renders(reader, factory, run["run_id"]) == pinned(case, run["run_id"]), (case, run["run_id"])
