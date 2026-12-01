from pathlib import Path

import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_orchestration import drain
from round_robin.database.models import ReportVersion
from round_robin.fixtures import sample_brief
from round_robin.operations import recovery


def _backup(application, destination):
    settings = application.state.settings
    artifacts = settings.artifact_directory
    return recovery.backup(
        application.state.engine, artifacts, destination, artifacts.parent / "deletion-manifest.jsonl",
        control_directory=settings.durability_control_directory,
    )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-2")
def test_persistence_schema_2(application, client, tmp_path, monkeypatch):
    meeting = create(client)
    assert client.get("/ready").status_code == 200
    healthy = tmp_path / "healthy_backup"
    assert _backup(application, healthy)["status"] == "backup_saved"
    synthetic_limit = (healthy / "snapshot.json").stat().st_size - 1
    assert synthetic_limit > 0
    monkeypatch.setattr(recovery, "MAX_SNAPSHOT_BYTES", synthetic_limit)

    oversized = tmp_path / "oversized_backup"
    try:
        result = _backup(application, oversized)
    except recovery.OperationError as error:
        assert "restoration size" in str(error)
        assert not oversized.exists()
    else:
        assert result["status"] in {"backup_saved", "backup_too_large", "backup_skipped"}
    assert not list(tmp_path.glob(".backup_pending_*"))
    assert client.get(f"/api/meetings/{meeting['id']}").status_code == 200
    created = client.post("/api/meetings", json=command(
        brief={**sample_brief().model_dump(mode="json"), "title": "A later supplier comparison"},
    ))
    edited = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(
        brief={**meeting["draft"], "title": "An updated supplier comparison"},
        expected_revision=meeting["draft_revision"],
    ))
    readiness = client.get("/ready")
    if (readiness.status_code == 503 and readiness.json()["reason"] == "durability_compromised"
            and created.status_code == edited.status_code == 503
            and created.json()["error"]["code"] == edited.json()["error"]["code"] == "durability_compromised"):
        raise AuditBehaviorFailure(
            "persistence-schema-2", "An oversized backup alone left an otherwise healthy deployment read-only",
        )
    assert readiness.status_code == 200, readiness.text
    assert created.status_code == 201, created.text
    assert edited.status_code == 200, edited.text


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-2")
def test_operations_recovery_2(application, client, tmp_path):
    first, second = create(client), create(client)
    first_id, second_id = first["id"], second["id"]
    deleted = client.request("DELETE", f"/api/meetings/{first_id}", json=command())
    assert deleted.status_code == 200, deleted.text
    manifest = application.state.settings.artifact_directory.parent / "deletion-manifest.jsonl"
    assert {record["meeting_id"] for record in recovery.read_manifest(manifest)} == {first_id}
    assert _backup(application, tmp_path / "before_torn_append")["status"] == "backup_saved"
    with manifest.open("ab") as stream:
        stream.write(b'{"meeting_id":"meeting_interrupted","owner_id":')

    deleted = client.request("DELETE", f"/api/meetings/{second_id}", json=command())
    assert deleted.status_code == 200, deleted.text
    assert client.get(f"/api/meetings/{second_id}").status_code == 410
    destination = tmp_path / "after_torn_append"
    try:
        result = _backup(application, destination)
    except recovery.OperationError as error:
        assert not destination.exists()
        if str(error) == "Deletion manifest is corrupt or incomplete; restoration remains closed":
            raise AuditBehaviorFailure(
                "operations-recovery-2", "A torn append invalidated both a later committed deletion and the next backup",
            ) from error
        raise
    assert result["status"] == "backup_saved"
    assert {record["meeting_id"] for record in recovery.read_manifest(manifest)} == {first_id, second_id}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-11")
def test_operations_recovery_11(application, client, tmp_path, monkeypatch):
    private_title = "Synthetic private quote review for audit cleanup"
    meeting = create(client, brief={**sample_brief().model_dump(mode="json"), "title": private_title})
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    drain(application.state.session_factory)
    with application.state.session_factory() as session:
        report_id = session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id))
        assert report_id is not None
    exported = client.post(f"/api/runs/{run_id}/exports", json=command(report_id=report_id, format="markdown"))
    assert exported.status_code in {200, 201}, exported.text
    assert exported.json()["status"] == "ready"
    original_write = recovery._private_write
    reached_snapshot = []

    def interrupt_after_artifact_copy(path: Path, content: bytes):
        original_write(path, content)
        if path.name == "deletion-manifest.snapshot.jsonl":
            copies = list((path.parent / "artifacts").glob("*"))
            assert any(private_title.encode() in copy.read_bytes() for copy in copies)
            reached_snapshot.append(path)
            raise KeyboardInterrupt("synthetic operator interruption")

    monkeypatch.setattr(recovery, "_private_write", interrupt_after_artifact_copy)
    destination = tmp_path / "interrupted_backup"
    with pytest.raises(KeyboardInterrupt, match="synthetic operator interruption"):
        _backup(application, destination)
    assert len(reached_snapshot) == 1 and not destination.exists()
    staging = reached_snapshot[0].parent
    if staging.is_dir() and any(private_title.encode() in copy.read_bytes()
                                for copy in (staging / "artifacts").glob("*")):
        raise AuditBehaviorFailure(
            "operations-recovery-11", "Interrupting backup left a private export copy in unpublished staging",
        )
    assert not staging.exists()
