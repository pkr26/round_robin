"""Saved reports are read as published and are tamper-evident (exports-read-adapters-3, persistence-schema-5; fix #17).

The strict tests of the audit's acceptance: a report or contribution altered by a direct SQL edit is refused on read and on
export, also with every unkeyed digest recomputed and through the old escape hatches (2); a report published under a newer
policy version validates with its own reducers and an older one is never re-derived with them (3). The golden suite
(backend/tests/golden/reports) holds (1).

On the parent commit (7e7a8b8) every test here fails but two: test_untouched_contributions_are_served_as_committed, which
checks behaviour the change keeps, and the recommendation case of test_an_altered_decision_field_is_refused_on_read_and_on_export,
a forgery that the parent's re-derived decision rules already refused. Each of the others fails there for the audit's
stated reasons (a forged field or contribution is read or exported as the original, or a rule change makes a saved report
unreadable or re-publishes it differently) or because it uses something fix #17 added (the seal and its refusal reasons,
the seal columns and their migration, the reseal helper, or reporting.ALGORITHM_POLICY_VERSION).
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import select, update

from round_robin.database.models import Event, EvidenceRecord, ReportVersion, Run, Step
from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
from round_robin.schemas.runtime import RuntimeDecisionReport

from backend.tests.test_orchestration import drain, seed
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "backend" / "migrations" / "versions" / "6682d49e23b1_seal_saved_reports_and_contributions.py"
SENTINEL = "TAMPERED sign the contract today"


def report_row(session, run_id):
    return session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))


def api(factory, tmp_path):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from round_robin.api.auth import require_owner
    from round_robin.app import create_app
    from round_robin.configuration import Settings
    app = create_app(str(factory.kw["bind"].url), settings=replace(Settings(), artifact_directory=tmp_path / "private",
                                                                   durability_control_directory=tmp_path / "control"))
    app.dependency_overrides[require_owner] = lambda: "owner_test"
    return TestClient(app, raise_server_exceptions=False)


def plain_sha256(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def recompute_unkeyed(session, run_id):
    """A writer without the key recomputes every plain digest the rows and their events carry (none before the fix)."""
    for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)):
        if getattr(row, "content_sha256", None) is not None:
            row.content_sha256 = plain_sha256(row.content)
            for event in session.scalars(select(Event).where(Event.run_id == run_id)):
                if isinstance(event.payload, dict) and event.payload.get("report_id") == row.id and "content_sha256" in event.payload:
                    event.payload = {**event.payload, "content_sha256": row.content_sha256}
    for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None))):
        if getattr(step, "result_sha256", None) is not None:
            step.result_sha256 = plain_sha256(step.result_json)
            for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")):
                if event.payload.get("step_id") == step.id and "result_sha256" in event.payload:
                    event.payload = {**event.payload, "result_sha256": step.result_sha256}


# --- (2) an altered report or contribution is refused on read and on export -------------------------------------------

@pytest.mark.parametrize("field", ["next_action", "tradeoff", "recommendation"])
def test_an_altered_decision_field_is_refused_on_read_and_on_export(factory, tmp_path, field):
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        report_id, content = row.id, deepcopy(row.content)
        if field == "recommendation":
            assert content["recommendation"] or content["comparison"]
            content["recommendation"] = {"option_id": content["comparison"][-1]["option_id"], "summary": SENTINEL, "conditions": []}
        else:
            content[field] = SENTINEL
        row.content = content
        recompute_unkeyed(session, run_id)
    with api(factory, tmp_path) as client:
        shown = {path: client.get(f"/api/runs/{run_id}/{path}") for path in ("report", "reports/1", "snapshot")}
        exported = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": "markdown"})
        calculation = client.get(f"/api/runs/{run_id}/calculations/{content['calculations'][0]['id']}", params={"report_id": report_id})
    for path, response in shown.items():
        assert response.status_code == 503 and SENTINEL not in response.text, (path, response.status_code)
        assert response.json()["error"]["code"] == "saved_result_unavailable"
    assert exported.status_code == 409 and exported.json()["error"]["code"] == "report_invalid", exported.text
    assert calculation.status_code == 409, calculation.text


def test_an_altered_contribution_is_refused_on_its_page_and_under_every_report_that_rests_on_it(factory, tmp_path):
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
        result = deepcopy(step.result_json)
        result["output"]["summary"] = SENTINEL
        step.result_json = result
        recompute_unkeyed(session, run_id)
    with api(factory, tmp_path) as client:
        page = client.get(f"/api/runs/{run_id}/messages")
        report = client.get(f"/api/runs/{run_id}/report")
    assert page.status_code == 503 and SENTINEL not in page.text, page.text
    assert report.status_code == 503, report.text


def test_untouched_contributions_are_served_as_committed(factory, tmp_path):
    run_id = seed(factory)
    drain(factory)
    with api(factory, tmp_path) as client:
        page = client.get(f"/api/runs/{run_id}/messages")
    with factory() as session:
        saved = {step.id: step.result_json for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None)))}
    assert page.status_code == 200 and {item["id"]: item["contribution"] for item in page.json()["items"]} == saved


def test_evidence_rewritten_with_its_own_digest_is_refused_under_the_report_that_cites_it(factory, tmp_path):
    """f5_integrity_probe: the passage text and title edited, with the row's and the content's SHA-256 recomputed."""
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        source = session.get(EvidenceRecord, row.content["evidence_ids"][0])
        content = deepcopy(source.content)
        content["text"], content["source_title"] = SENTINEL, SENTINEL
        content["sha256"] = source.sha256 = hashlib.sha256(SENTINEL.encode()).hexdigest()
        source.content = content
        report_id = row.id
    with api(factory, tmp_path) as client:
        report = client.get(f"/api/runs/{run_id}/report")
        exported = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": "markdown"})
    assert report.status_code == 503 and exported.status_code == 409, (report.text, exported.text)


# --- what the seal binds ------------------------------------------------------------------------------------------------

def test_publication_and_commit_seal_their_records_and_chain_the_digests_into_the_journal(factory):
    from round_robin.reports import integrity
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        row = report_row(session, run_id)
        assert row.content_sha256 == integrity.digest(row.content) and row.content_seal.startswith("rr-seal-v1:")
        published = integrity.publication_event(session, row)
        assert published.event_type == "report.published" and published.sequence == row.event_cutoff
        assert published.payload["content_sha256"] == row.content_sha256
        integrity.verify_report_version(session, row)
        commits = integrity.commit_events(session, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None))))
        assert steps and set(commits) == {step.id for step in steps}
        for step in steps:
            assert step.result_sha256 == integrity.digest(step.result_json) == commits[step.id].payload["result_sha256"]
            integrity.verify_step_result(step, event=commits[step.id])


def test_a_seal_binds_the_record_its_journal_event_and_the_key(factory, monkeypatch, caplog):
    from round_robin.reports import integrity
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        row = report_row(session, run_id)
        read = read_runtime_report(session, row)
        # Another key: refused, and the operator's log says why; the saved bytes are untouched.
        monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", "another-deployment-key-0123456789abcdef")
        with caplog.at_level(logging.WARNING, logger="round_robin.reports.read_adapters"), pytest.raises(UnreadableReport, match="report_integrity_failed"):
            read_runtime_report(session, row)
        assert "seal_key_changed" in caplog.text and row.content["next_action"] not in caplog.text
        # Restoring the key restores the read: nothing was lost.
        monkeypatch.undo()
        assert read_runtime_report(session, row) == read
        for broken, reason in ((None, "seal_missing"), ("rr-seal-v0:abc:def", "seal_scheme_unknown"),
                               (row.content_seal[:-1] + ("0" if row.content_seal[-1] != "0" else "1"), "seal_mismatch")):
            stand_in = type("Row", (), {key: getattr(row, key) for key in ("id", "run_id", "version", "event_cutoff", "created_at", "content", "content_sha256")})()
            stand_in.content_seal = broken
            with pytest.raises(integrity.IntegrityFailure, match=reason):
                integrity.verify_report_version(session, stand_in)


@pytest.mark.parametrize("damage", ["event_deleted", "event_digest", "event_version", "event_duplicated", "cutoff", "created_at"])
def test_the_publication_event_and_the_record_identity_are_part_of_the_seal(factory, damage):
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        event = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "report.published"))
        if damage == "event_deleted":
            session.delete(event)
        elif damage == "event_digest":
            event.payload = {key: value for key, value in event.payload.items() if key != "content_sha256"}
        elif damage == "event_version":
            event.payload = {**event.payload, "version": 7}
        elif damage == "event_duplicated":
            session.add(Event(id="event_copy", run_id=run_id, sequence=row.event_cutoff + 50, event_type="report.reassessed", payload=dict(event.payload)))
        elif damage == "cutoff":
            row.event_cutoff -= 1
            row.content = {**row.content, "event_cutoff": row.event_cutoff}
            row.content_sha256 = plain_sha256(row.content)
        else:
            from datetime import timedelta
            row.created_at = row.created_at + timedelta(seconds=1)
    with factory() as session:
        with pytest.raises(UnreadableReport, match="report_integrity_failed"):
            read_runtime_report(session, report_row(session, run_id))


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=st.data())
def test_property_any_single_change_to_a_sealed_report_or_contribution_is_refused(factory, data):
    """Whatever one value a writer changes, anywhere in the saved report or in a committed contribution, the read refuses it."""
    run_id = "run_one"
    with factory() as session:
        if report_row(session, run_id) is None:
            seed(factory)
            drain(factory)
    with factory() as session:
        row = report_row(session, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None)).order_by(Step.id)))
        target = data.draw(st.sampled_from(["report", *range(len(steps))]))
        record = row if target == "report" else steps[target]
        value = deepcopy(record.content if target == "report" else record.result_json)
        paths = []

        def walk(node, path):
            if isinstance(node, dict):
                for key, child in node.items():
                    walk(child, (*path, key))
            elif isinstance(node, list):
                for index, child in enumerate(node):
                    walk(child, (*path, index))
            else:
                paths.append(path)
        walk(value, ())
        path = data.draw(st.sampled_from(paths))
        parent = value
        for key in path[:-1]:
            parent = parent[key]
        old = parent[path[-1]]
        new = data.draw(st.one_of(st.text(max_size=20), st.integers(), st.booleans(), st.none()).filter(lambda item: item != old or type(item) is not type(old)))
        parent[path[-1]] = new
        if target == "report":
            row.content = value
        else:
            record.result_json = value
        session.flush()
        with pytest.raises(UnreadableReport):
            read_runtime_report(session, row)
        session.rollback()


# --- reads render the stored content; publication checks the decision rules ------------------------------------------------

def test_a_saved_report_is_read_as_stored_whatever_todays_reducers_say(factory, monkeypatch):
    """A report published under a rule that today's code would derive differently still reads exactly as published."""
    from round_robin.reports import insights, readiness
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        before = read_runtime_report(session, report_row(session, run_id))
    monkeypatch.setattr(readiness, "derive_readiness", lambda **options: ("no_feasible_option", ["Release N+1: nothing is feasible."]))
    monkeypatch.setattr(insights, "cost_comparison", lambda required, comparisons: {"cost_frontier_option_ids": [], "tied_lowest_cost_option_ids": []})
    with factory() as session:
        assert read_runtime_report(session, report_row(session, run_id)) == before


def test_structure_references_and_arithmetic_are_still_checked_on_a_sealed_report(factory):
    """Sealed as it stands (a row saved before seals existed), a report whose total disagrees with its calculation is still
    refused: only the decision rules move to publication."""
    from report_seals import reseal
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        content = deepcopy(row.content)
        option = next(item for item in content["comparison"] if item["known_subtotal"] is not None)
        option["known_subtotal"] = "0.01" if option["known_subtotal"] != "0.01" else "0.02"
        row.content = content
        reseal(session, run_id)
    with factory() as session:
        with pytest.raises(UnreadableReport, match="could not be safely read"):
            read_runtime_report(session, report_row(session, run_id))


def test_a_report_published_under_a_newer_policy_version_validates_with_its_own_reducers(factory, monkeypatch):
    """(3) Release N+1 bumps algorithm_policy_version and tightens readiness. Its reports carry the new version and the
    publication gate checks them against the new reducer; the older reports are never re-derived with it; and rolling the
    code back leaves the newer reports readable."""
    from round_robin.orchestration import reporting
    from round_robin.reports import readiness
    older = seed(factory, suffix="older")
    drain(factory)
    original = readiness.derive_readiness

    flip = {"conditional": "insufficient_evidence", "insufficient_evidence": "conditional"}

    def release_n_plus_1(**options):
        derived, _ = original(**options)
        return flip.get(derived, derived), ["Release N+1 weighs unverified essential dependencies differently."]

    with factory() as session:
        old = read_runtime_report(session, report_row(session, older))
    current = reporting.ALGORITHM_POLICY_VERSION
    release = f"{current}_release_n_plus_1"
    assert old["algorithm_policy_version"] == current and old["readiness"] in flip
    monkeypatch.setattr(reporting, "ALGORITHM_POLICY_VERSION", release)
    monkeypatch.setattr(readiness, "derive_readiness", release_n_plus_1)
    monkeypatch.setattr(reporting, "derive_readiness", release_n_plus_1)
    newer = seed(factory, suffix="newer")
    drain(factory)
    with factory() as session:
        new = read_runtime_report(session, report_row(session, newer))
        assert read_runtime_report(session, report_row(session, older)) == old
    assert new["algorithm_policy_version"] == release and new["readiness"] == flip[old["readiness"]]
    context = {"publication": True, "run_id": newer, "allowed_evidence_ids": new["evidence_ids"], "allowed_contribution_ids": new["contribution_ids"]}
    RuntimeDecisionReport.model_validate(new, context=context)
    monkeypatch.undo()
    with pytest.raises(ValueError, match="does not match the authoritative reducer"):
        RuntimeDecisionReport.model_validate(new, context=context)
    with factory() as session:
        assert read_runtime_report(session, report_row(session, newer)) == new


# --- the escape hatches are closed ------------------------------------------------------------------------------------

def test_a_journal_era_run_never_re_derives_its_obligations_at_re_publication(factory, monkeypatch):
    """A rule that opens a new obligation cannot add one to an old run's re-published report that its journal never
    recorded, which its own reader would then refuse."""
    from round_robin.research import discussion
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "succeeded")))
        saved = {item["id"] for item in discussion.discussion_issues(run, steps)}
        original = discussion._openings
        monkeypatch.setattr(discussion, "_openings", lambda run, step, output: [*original(run, step, output), {
            "id": discussion._issue_id(run.id, step.id, "dissent", "new"), "concern": "A new rule's obligation.", "severity": "minor", "origin": "dissent"}])
        assert {item["id"] for item in discussion.discussion_issues(run, steps)} == saved
        legacy = SimpleNamespace(id=run.id, input_snapshot=run.input_snapshot,
                                 configuration={key: value for key, value in run.configuration.items() if key != "discussion_policy_version"})
        assert len(discussion.discussion_issues(legacy, steps)) > len(saved)


def test_an_attestation_reads_the_parent_report_through_the_verified_reader(factory, tmp_path):
    parent = seed(factory, suffix="parent")
    drain(factory)
    child = seed(factory, suffix="child")
    with factory.begin() as session:
        run = session.get(Run, child)
        run.parent_run_id, run.meeting_id = parent, session.get(Run, parent).meeting_id
    drain(factory)
    with factory.begin() as session:
        parent_row = report_row(session, parent)
        parent_id = parent_row.id
        parent_row.content = {**parent_row.content, "readiness": "ready_to_choose"}
    with api(factory, tmp_path) as client:
        view = client.get(f"/api/runs/{child}/assessments").json()
        target = next(item for item in view["targets"] if item["target_type"] == "option_costs" and item["reference_ids"])
        attested = client.post(f"/api/runs/{child}/assessments", json={
            "command_id": str(uuid4()), "expected_run_version": view["run_version"], "target_type": "option_costs", "option_id": target["option_id"],
            "requirement_id": None, "target_hash": target["target_hash"], "reference_ids": target["reference_ids"], "result": "supported",
            "valid_until": None, "attestation": "I checked every entered cost line against the supplier's own quote."})
        report = client.get(f"/api/runs/{child}/report")
    assert attested.status_code == 201, attested.text
    assert report.status_code == 200 and report.json()["parent_report_id"] == parent_id
    assert any("prior report is unavailable" in item for item in report.json()["change_summary"]), report.json()["change_summary"]
    with factory() as session:
        published = session.scalar(select(Event).where(Event.run_id == child, Event.event_type == "report.reassessed"))
        assert published.payload["content_sha256"] == report_row(session, child).content_sha256


# --- the upgrade: rows saved before seals existed are sealed once ------------------------------------------------------------

def _migration():
    spec = importlib.util.spec_from_file_location("seal_saved_reports_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unseal(factory):
    with factory.begin() as session:
        session.execute(update(ReportVersion).values(content_sha256=None, content_seal=None))
        session.execute(update(Step).values(result_sha256=None, result_seal=None))
        for event in session.scalars(select(Event)):
            if isinstance(event.payload, dict) and {"content_sha256", "result_sha256"} & set(event.payload):
                event.payload = {key: value for key, value in event.payload.items() if key not in {"content_sha256", "result_sha256"}}


def test_the_upgrade_seals_every_saved_row_once_as_the_product_verifies_it(factory):
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        before = read_runtime_report(session, report_row(session, run_id))
        sealed = (report_row(session, run_id).content_seal, {step.id: step.result_seal for step in session.scalars(select(Step).where(Step.result_json.is_not(None)))})
    _unseal(factory)
    with factory() as session, pytest.raises(UnreadableReport, match="report_integrity_failed"):
        read_runtime_report(session, report_row(session, run_id))
    with factory.kw["bind"].begin() as connection:
        counts = _migration().backfill(connection)
    with factory() as session:
        assert counts == {"report_versions": 1, "steps": len(sealed[1])}
        assert read_runtime_report(session, report_row(session, run_id)) == before
        # A backfill seal binds the journal event as it stood, without a digest, so it differs from the publication's.
        assert report_row(session, run_id).content_seal != sealed[0]
    with factory.kw["bind"].begin() as connection:
        assert _migration().backfill(connection) == {"report_versions": 0, "steps": 0}


def test_the_upgrade_reseals_a_published_row_exactly_after_a_downgrade(factory):
    """Downgrading drops the seal columns but keeps the digests in the journal; upgrading again rebinds the same seals."""
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        sealed = report_row(session, run_id).content_seal
    with factory.begin() as session:
        session.execute(update(ReportVersion).values(content_sha256=None, content_seal=None))
        session.execute(update(Step).values(result_sha256=None, result_seal=None))
    with factory.kw["bind"].begin() as connection:
        _migration().backfill(connection)
    with factory() as session:
        assert report_row(session, run_id).content_seal == sealed


@pytest.mark.parametrize("history", ["two_publication_events", "two_commit_events", "chained_digest_differs"])
def test_the_upgrade_never_seals_a_corrupt_history(factory, history):
    run_id = seed(factory)
    drain(factory)
    if history != "chained_digest_differs":
        _unseal(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        if history == "two_publication_events":
            session.add(Event(id="event_extra", run_id=run_id, sequence=900, event_type="report.reassessed", payload={"report_id": row.id, "version": 1}))
        elif history == "two_commit_events":
            step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
            session.add(Event(id="event_extra", run_id=run_id, sequence=900, event_type="content.committed", payload={"step_id": step.id}))
        else:
            session.execute(update(ReportVersion).values(content_sha256=None, content_seal=None))
            row.content = {**row.content, "next_action": SENTINEL}
    with factory.kw["bind"].begin() as connection:
        _migration().backfill(connection)
    with factory() as session, pytest.raises(UnreadableReport, match="report_integrity_failed"):
        read_runtime_report(session, report_row(session, run_id))


# --- every refusal names its reason ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("damage, reason", [
    ("publication_digest_changed", "publication_event_digest"),
    ("commit_digest_changed", "commit_event_mismatch"),
    ("commit_names_another_step", "commit_event_mismatch"),
    ("commit_twice_before_cutoff", "commit_event_ambiguous"),
    ("commit_of_a_missing_step", "committed_step_missing"),
    ("commit_of_a_blank_step", "commit_event_invalid"),
])
def test_each_journal_mismatch_is_refused_with_its_reason(factory, damage, reason, caplog):
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        commits = [event for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed").order_by(Event.sequence))]
        published = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "report.published"))
        if damage == "publication_digest_changed":
            published.payload = {**published.payload, "content_sha256": "0" * 64}
        elif damage == "commit_digest_changed":
            commits[0].payload = {**commits[0].payload, "result_sha256": "0" * 64}
        elif damage == "commit_names_another_step":
            # Two steps' events swapped: each event now names the other step, whose seal binds a different sequence.
            first, second = commits[0].payload["step_id"], commits[1].payload["step_id"]
            commits[0].payload = {**commits[0].payload, "step_id": second}
            commits[1].payload = {**commits[1].payload, "step_id": first}
        else:
            # Sequences below the run's first event and within the report's cutoff.
            step_id = {"commit_twice_before_cutoff": commits[0].payload["step_id"], "commit_of_a_missing_step": "step_never_saved",
                       "commit_of_a_blank_step": "   "}[damage]
            session.add(Event(id="event_extra", run_id=run_id, sequence=-1, event_type="content.committed", payload={"step_id": step_id}))
    with factory() as session, caplog.at_level(logging.WARNING, logger="round_robin.reports.read_adapters"):
        with pytest.raises(UnreadableReport, match="report_integrity_failed"):
            read_runtime_report(session, report_row(session, run_id))
    assert f"({reason})" in caplog.text, caplog.text


def test_a_writer_cannot_seal_bytes_that_differ_from_their_digest(factory):
    from round_robin.reports import integrity
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        row = report_row(session, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
        row.content_sha256, step.result_sha256 = "0" * 64, "0" * 64
        with pytest.raises(integrity.IntegrityFailure, match="publication_digest"):
            integrity.seal_report_version(session, row, event=None)
        with pytest.raises(integrity.IntegrityFailure, match="commit_digest"):
            integrity.seal_step_result(step, event=None)
        session.rollback()


def test_the_upgrade_seals_contributions_without_a_journal_event_and_reports_without_cited_sources(factory, tmp_path):
    """Rows saved by earlier writers: a contribution whose commit event is gone and a report that lists no evidence."""
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        row = report_row(session, run_id)
        row.content = {key: value for key, value in row.content.items() if key != "evidence_ids"}
        intake = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
        session.add(Step(id="step_legacy", run_id=run_id, stage="probe", role_slot_id="probe", provider="openai", status="succeeded",
                         result_json={"output": {"summary": "An earlier writer's contribution."}}))
        intake_id = intake.id
    _unseal(factory)
    with factory.kw["bind"].begin() as connection:
        counts = _migration().backfill(connection)
    assert counts["report_versions"] == 1
    with factory() as session:
        assert read_runtime_report(session, report_row(session, run_id))["id"] == report_row(session, run_id).id
    with api(factory, tmp_path) as client:
        page = client.get(f"/api/runs/{run_id}/messages", params={"limit": 50})
    assert page.status_code == 200 and {"step_legacy", intake_id} <= {item["id"] for item in page.json()["items"]}
