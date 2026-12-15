"""Build the golden report databases and their pinned renders (README.md in this folder).

    uv run python backend/tests/golden/reports/build_golden_reports.py

Runs three small deployments through today's product code, offline (the deterministic simulator and scripted live
advisers; no provider is called and no key is used), dumps every row of each as JSON into ``databases/``, reloads each
dump exactly as the tests do and writes what an owner reads of every saved report into ``expected/``. It also copies the
2026-11-16 reports from docs/evidence byte for byte into ``evidence-2026-11-16/`` with their recorded digests and pins
their renders. Run it only to add a fixture deliberately; the fixtures are history, and a test that stops matching them
is a regression, not a reason to rebuild.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[4]
sys.path[:0] = [str(ROOT / "backend" / "src"), str(ROOT / "backend" / "tests"), str(ROOT / "backend" / "tests" / "register"), str(ROOT)]

from golden_support import (DATABASES, EVIDENCE_COPIES, EXPECTED, GOLDEN_KEY, client as golden_client, dump, load,  # noqa: E402
                            pdf_text, renders)

EVIDENCE_SOURCE = ROOT / "docs" / "evidence" / "code-review-second-pass-2026-11-16"
EVIDENCE_NAMES = ("data-readiness-excluded-100-report.json", "data-readiness-included-0-report.json", "data-readiness-included-100-report.json",
                  "data-readiness-not_applicable-0-report.json", "data-readiness-perfect-review-report.json")
#: The title the historical reports are rendered under (a bare report carries none).
EVIDENCE_TITLE = "Historical runtime report of 2026-11-16"
PROVIDER_CREDENTIALS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "BRAVE_SEARCH_API_KEY")


def _command(**fields):
    from uuid import uuid4
    return {"command_id": str(uuid4()), **fields}


def _api_meeting(client, brief, *, registry=None, factory=None):
    from test_orchestration import drain
    meeting = client.post("/api/meetings", json=_command(brief=brief))
    assert meeting.status_code == 201, meeting.text
    meeting = meeting.json()
    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json=_command(expected_draft_revision=meeting["draft_revision"], mode="simulated"))
    assert quote.status_code == 200, quote.text
    run = client.post(f"/api/meetings/{meeting['id']}/runs", json=_command(preflight_id=quote.json()["id"], expected_draft_revision=meeting["draft_revision"]))
    assert run.status_code == 202, run.text
    drain(factory, registry)
    return meeting, run.json()["id"]


def status_quo_with_follow_up(directory: Path) -> dict:
    """A simulated meeting whose cheapest option is the status quo, and its linked follow-up with a larger budget."""
    from dataclasses import replace as replace_settings
    from fastapi.testclient import TestClient
    from round_robin.app import create_app
    from round_robin.configuration import Settings
    from register_support import labels_case
    from test_orchestration import drain
    app = create_app(f"sqlite:///{directory / 'build.sqlite'}", settings=replace_settings(Settings(), artifact_directory=directory / "private"), initialize=True)
    factory = app.state.session_factory
    brief = labels_case().model_dump(mode="json")
    brief["options"] = [brief["options"][2], brief["options"][0], brief["options"][1]]
    with TestClient(app) as client:
        meeting, parent = _api_meeting(client, brief, factory=factory)
        draft = client.get(f"/api/meetings/{meeting['id']}/draft").json()
        changed = {**draft["brief"], "budget": "3000"}
        linked = client.post(f"/api/meetings/{meeting['id']}/follow-ups", json=_command(parent_run_id=parent, expected_draft_revision=draft["revision"], brief=changed))
        assert linked.status_code == 201, linked.text
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json=_command(expected_draft_revision=linked.json()["draft_revision"], mode="simulated"))
        assert quote.status_code == 200, quote.text
        child = client.post(f"/api/meetings/{meeting['id']}/runs", json=_command(preflight_id=quote.json()["id"], expected_draft_revision=linked.json()["draft_revision"]))
        assert child.status_code == 202, child.text
        drain(factory)
    app.state.engine.dispose()
    return {"factory": factory, "runs": [{"run_id": parent, "owner_id": "owner_local", "kind": "status quo on the cost frontier"},
                                          {"run_id": child.json()["id"], "owner_id": "owner_local", "kind": "linked follow-up of the first run"}]}


def objections(directory: Path) -> dict:
    """A simulated meeting with a journal: a material objection the synthesis and audit only answer, and adviser dissent."""
    from dataclasses import replace as replace_settings
    from fastapi.testclient import TestClient
    from round_robin.app import create_app
    from round_robin.configuration import Settings
    from register_support import PROVIDERS, PatchedSimulated, meeting_brief

    def script(provider, request, n):
        reference = min(request.allowed_reference_ids) if request.allowed_reference_ids else None
        if request.stage == "proposal" and provider == "openai":
            return {"objections": [{"alias": "new_objection_1", "concern": "Installation inclusion needs independent review.", "severity": "material",
                                    "reference_ids": [reference]}], "dissent": ["Delivery dates may slip in the first quarter."]}
        if request.stage in {"synthesis", "audit"} and request.open_objections:
            return {"objection_responses": [{"objection_id": item["id"], "disposition": "answered", "response": "The supplied passage addresses it.",
                                             "reference_ids": [reference]} for item in request.open_objections if item["severity"] == "material"]}
        return None

    app = create_app(f"sqlite:///{directory / 'build.sqlite'}", settings=replace_settings(Settings(), artifact_directory=directory / "private"), initialize=True)
    factory = app.state.session_factory
    with TestClient(app) as client:
        _, run_id = _api_meeting(client, meeting_brief().model_dump(mode="json"), registry={name: PatchedSimulated(name, script) for name in PROVIDERS}, factory=factory)
    app.state.engine.dispose()
    return {"factory": factory, "runs": [{"run_id": run_id, "owner_id": "owner_local", "kind": "journal-backed objections and dissent"}]}


def attested_live(directory: Path) -> dict:
    """A live meeting with scripted advisers, then an owner who attests every input the assessments route accepts."""
    import pytest
    from register_support import attest_all, make_factory, ref_for, run_live, verdict

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [a], "constraints": [verdict("option_a", "requirement_goal", "pass", a)]}

    factory = make_factory(directory / "db")
    monkeypatch = pytest.MonkeyPatch()
    try:
        meeting = run_live(factory, monkeypatch, script, suffix="golden")
        attest_all(factory, directory, meeting.run_id, {("option_a", "requirement_goal"): "pass", ("option_b", "requirement_goal"): "pass"})
    finally:
        monkeypatch.undo()
    return {"factory": factory, "runs": [{"run_id": meeting.run_id, "owner_id": "owner_test", "kind": "live, with the owner's attestations"}]}


CASES = {"status-quo-follow-up": status_quo_with_follow_up, "objections": objections, "attested-live": attested_live}


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def build_case(name: str, scratch: Path) -> None:
    from round_robin.operations.recovery import schema_head
    (scratch / name).mkdir(parents=True)
    built = CASES[name](scratch / name)
    fixture = {"case": name, "schema_revision": schema_head(), "key": "GOLDEN_KEY in golden_support.py", "runs": built["runs"], "tables": dump(built["factory"])}
    _write(DATABASES / f"{name}.json", (json.dumps(fixture, indent=1, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
    built["factory"].kw["bind"].dispose()
    reloaded = load(json.loads((DATABASES / f"{name}.json").read_text(encoding="utf-8")), scratch / f"{name}-reloaded")
    owners = {run["owner_id"] for run in fixture["runs"]}
    assert len(owners) == 1, "one owner per golden database"
    with golden_client(reloaded, scratch / f"{name}-reloaded", owners.pop()) as client:
        for run in fixture["runs"]:
            for filename, content in renders(client, reloaded, run["run_id"]).items():
                _write(EXPECTED / name / run["run_id"] / filename, content)
    reloaded.kw["bind"].dispose()


def copy_evidence() -> None:
    from round_robin.reports.exports import render_saved_report
    from round_robin.schemas.runtime import RuntimeDecisionReport
    index = json.loads((EVIDENCE_SOURCE / "evidence-index.json").read_text(encoding="utf-8"))["sha256"]
    manifest = {"source": "docs/evidence/code-review-second-pass-2026-11-16/evidence (evidence-index.json records each digest)",
                "title": EVIDENCE_TITLE, "reports": {}}
    for name in EVIDENCE_NAMES:
        EVIDENCE_COPIES.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(EVIDENCE_SOURCE / "evidence" / name, EVIDENCE_COPIES / name)
        raw = (EVIDENCE_COPIES / name).read_bytes()
        import hashlib
        digest = hashlib.sha256(raw).hexdigest()
        assert digest == index[f"evidence/{name}"], name
        manifest["reports"][name] = digest
        body = json.loads(raw)
        report = RuntimeDecisionReport.model_validate(body, context={"run_id": body["run_id"], "allowed_evidence_ids": body["evidence_ids"],
                                                                     "allowed_contribution_ids": body["contribution_ids"]}).model_dump(mode="json")
        stem = name.removesuffix(".json")
        _write(EXPECTED / "evidence-2026-11-16" / stem / "export.json", render_saved_report(report, "json", title=EVIDENCE_TITLE)[0])
        _write(EXPECTED / "evidence-2026-11-16" / stem / "export.md", render_saved_report(report, "markdown", title=EVIDENCE_TITLE)[0])
        _write(EXPECTED / "evidence-2026-11-16" / stem / "export-pdf.txt", pdf_text(render_saved_report(report, "pdf", title=EVIDENCE_TITLE)[0]).encode("utf-8"))
    (EVIDENCE_COPIES / "MANIFEST.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def main() -> int:
    if any(os.environ.get(name) for name in PROVIDER_CREDENTIALS):
        print("build_golden_reports: refusing to run with provider credentials in the environment", file=sys.stderr)
        return 3
    os.environ["ROUND_ROBIN_COMMAND_HASH_KEY"] = GOLDEN_KEY
    os.environ.pop("ROUND_ROBIN_REAL_MODEL_V0", None)
    scratch = Path(tempfile.mkdtemp(prefix="golden-reports-"))
    try:
        for name in CASES:
            build_case(name, scratch)
        copy_evidence()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(f"built {len(CASES)} golden databases and {len(EVIDENCE_NAMES)} historical report copies")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
