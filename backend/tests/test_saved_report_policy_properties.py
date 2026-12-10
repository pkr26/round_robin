"""Saved discussion facts survive opening-rule changes and command replay."""

from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import String, cast, select

from backend.tests.test_audit_saved_report_behavior import _publish
from backend.tests.test_saved_report_policy_reassessment import _assessment_body, _complete_cost_brief, _provider_work
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import ReportVersion
from round_robin.research import discussion


@settings(max_examples=12, derandomize=True, deadline=None)
@given(
    mode=st.sampled_from(("raise", "drop", "severity", "identity", "concern")),
    reassessments=st.integers(min_value=1, max_value=3),
)
@example(mode="raise", reassessments=3)
@example(mode="drop", reassessments=2)
@example(mode="severity", reassessments=3)
@example(mode="identity", reassessments=2)
@example(mode="concern", reassessments=1)
def test_saved_opening_policy_changes_do_not_rewrite_owner_reassessment(tmp_path_factory, mode, reassessments):
    private = tmp_path_factory.mktemp("policy-projection")
    app = create_app(
        "sqlite:///" + str(private / "test.db"),
        settings=replace(Settings(), artifact_directory=private / "artifacts"),
        initialize=True,
    )
    try:
        with TestClient(app) as client:
            run_id, original = _publish(client, app, _complete_cost_brief())
            assert original["issues"]
            assert Path(discussion.__file__).is_relative_to(Path(__file__).resolve().parents[2])
            path = f"/api/runs/{run_id}"
            work = _provider_work(app, run_id)
            with app.state.session_factory() as session:
                stored = session.scalar(
                    select(cast(ReportVersion.content, String)).where(ReportVersion.id == original["id"])
                )
            rule = discussion._openings
            calls = []

            def changed(run, step, output):
                calls.append((run.id, step.id, mode))
                if mode == "raise":
                    raise ValueError("Synthetic later opening rule refuses old input")
                if mode == "drop":
                    return
                for opening in rule(run, step, output):
                    opening = deepcopy(opening)
                    if mode == "severity":
                        opening["severity"] = "critical" if opening["severity"] != "critical" else "minor"
                    elif mode == "identity":
                        opening["id"] = "objection_changed_" + opening["id"][-24:]
                    elif mode == "concern":
                        opening["concern"] = "Changed publication interpretation: " + opening["concern"]
                    yield opening

            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(discussion, "_openings", changed)
                for offset in range(1, reassessments + 1):
                    body = _assessment_body(client, path)
                    response = client.post(path + "/assessments", json=body)
                    assert response.status_code == 201, response.text
                    assert response.json()["report_version"] == original["version"] + offset
                    assert client.post(path + "/assessments", json=body).json() == response.json()
                    saved = client.get(path + "/report")
                    assert saved.status_code == 200, saved.text
                    assert saved.json()["issues"] == original["issues"]
                    assert saved.json()["usage"] == original["usage"]
                    assert client.get(path + f"/reports/{original['version']}").json() == original
                assert calls == []
                assert _provider_work(app, run_id) == work
                with app.state.session_factory() as session:
                    assert session.scalar(
                        select(cast(ReportVersion.content, String)).where(ReportVersion.id == original["id"])
                    ) == stored
    finally:
        app.state.engine.dispose()
