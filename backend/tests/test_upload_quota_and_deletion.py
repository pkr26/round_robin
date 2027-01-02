"""A meeting's file quota and the deletion of one file (rd-10-capacity-model; docs/adr/0032): what counts toward the five files of a
meeting and the 100 MiB of an owner, which file can be deleted, what its deletion leaves behind, and that no draft selects a file
that was deleted. Standard and council meetings share these rules."""

from __future__ import annotations

from dataclasses import replace
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import Text, select, text

from backend.tests.council.meeting_support import begin, command, create, preflight, saved, unreadable_json, upload, with_files
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Base, Command, Draft, Run, Upload

MIB = 1024 * 1024
FIVE = "This meeting already has five files selected or still uploading. Deselect one and save the draft, or delete an unfinished one, then upload again."
STORED = "Your files take up the 100 MiB kept for you. Delete a file that no review was given, then upload again."
FROZEN = "A review that has started was given this file, so it stays with that review. Deselect it to leave it out of the next one."


@pytest.fixture
def app(tmp_path):
    made = create_app(f"sqlite:///{tmp_path / 'files.db'}", settings=replace(Settings(), artifact_directory=tmp_path / "artifacts", council=True), initialize=True)
    yield made
    made.state.session_factory.kw["bind"].dispose()


@pytest.fixture
def client(app):
    with TestClient(app) as connection:
        yield connection


def delete(client, meeting: dict, upload_id: str, **body):
    return client.request("DELETE", f"/api/meetings/{meeting['id']}/uploads/{upload_id}", json=body or command())


def refused(answer) -> tuple:
    error = answer.json()["error"]
    return answer.status_code, error["code"], error["message"]


def put(app, meeting: dict, index: int, *, selected: bool = False, **columns) -> None:
    """A stored upload of the meeting, with ``columns``, that its saved draft selects or not."""
    with app.state.session_factory.begin() as session:
        row = {"id": f"upload_{index}", "meeting_id": meeting["id"], "owner_id": "owner_local", "status": "ready", "filename": f"{index}.txt", "media_type": "text/plain",
               "sha256": "1" * 64, "byte_size": 1, **columns}
        session.add(Upload(**row))
        if selected:
            draft = session.get(Draft, meeting["id"])
            draft.payload = {**draft.payload, "selected_attachment_ids": [*draft.payload["selected_attachment_ids"], row["id"]]}


#: The uploads a meeting already has, each as (selected, its columns), and what a new one of 10 bytes is told.
QUOTAS = {
    "five selected": ([(True, {})] * 5, FIVE), "four selected": ([(True, {})] * 4, None),
    "three selected and two unfinished": ([(True, {})] * 3 + [(False, {"status": "temporary"})] * 2, FIVE),
    "five unfinished": ([(False, {"status": "temporary"})] * 5, FIVE),
    "forty that are not selected": ([(False, {})] * 40, None), "five failed or deleted": ([(False, {"status": "failed"}), (False, {"status": "purged"})] * 3, None),
    "five selected, one of them failed": ([(True, {})] * 4 + [(True, {"status": "failed"})], None),
    "five unfinished of another meeting": ([(False, {"status": "temporary", "meeting_id": "other"})] * 5, None),
    "an owner's 100 MiB less 10 bytes": ([(False, {"byte_size": 50 * MIB}), (False, {"byte_size": 50 * MIB - 10, "meeting_id": "other"})], None),
    "one byte more": ([(False, {"byte_size": 50 * MIB}), (False, {"byte_size": 50 * MIB - 9, "meeting_id": "other"})], STORED),
    "another owner's 100 MiB": ([(False, {"byte_size": 100 * MIB, "owner_id": "owner_other"})], None),
}


@pytest.mark.parametrize("name", QUOTAS)
def test_the_five_files_are_those_selected_or_unfinished_and_every_stored_file_counts_toward_the_owners_storage(app, client, name):
    meeting, other = create(client), create(client)
    uploads, expected = QUOTAS[name]
    for index, (selected, columns) in enumerate(uploads):
        put(app, meeting, index, selected=selected, **{**columns, **({"meeting_id": other["id"]} if columns.get("meeting_id") == "other" else {})})
    answer = upload(client, meeting, "ten bytes.")
    assert (answer.status_code if expected is None else refused(answer)) == (201 if expected is None else (429, "quota_exceeded", expected))


def started(client, meeting: dict, council: bool) -> dict:
    answer = begin(client, meeting, preflight(client, meeting, council=council).json())
    assert answer.status_code == 202, answer.text
    return answer.json()


@pytest.mark.parametrize("council", [False, True], ids=["standard", "council"])
def test_a_file_that_a_run_was_given_stays_with_its_meeting(app, client, council):
    meeting = with_files(client, create(client), [("terms.txt", "The supplier's terms.")])
    (given,) = meeting["draft"]["selected_attachment_ids"]
    run = started(client, meeting, council)
    assert refused(delete(client, meeting, given)) == (409, "upload_frozen", FROZEN)
    # It stays once it is deselected and its run has ended, and a file that is not the run's goes.
    meeting = saved(client, meeting, selected_attachment_ids=[])
    spare = upload(client, meeting, "Other terms.", "other.txt").json()["id"]
    with app.state.session_factory.begin() as session:
        session.get(Run, run["id"]).status = "failed"
    assert refused(delete(client, meeting, given)) == (409, "upload_frozen", FROZEN)
    assert delete(client, meeting, spare).status_code == 200
    # A run whose frozen brief cannot be read might have been given any file of its meeting.
    other = upload(client, meeting, "More terms.", "more.txt").json()["id"]
    value, parameters = unreadable_json(app.state.session_factory)
    for damage in (value, "'{}'", "'[]'"):
        with app.state.session_factory.begin() as session:
            session.execute(text(f"UPDATE runs SET input_snapshot = {damage}"), parameters if damage == value else {})
        assert refused(delete(client, meeting, other)) == (409, "upload_frozen", FROZEN), damage


def test_a_free_or_unfinished_file_is_deleted_once_and_a_selected_or_foreign_one_is_refused(app, client):
    meeting, other = with_files(client, create(client), [("kept.txt", "The terms that the draft selects.")]), create(client)
    (selected,) = meeting["draft"]["selected_attachment_ids"]
    assert refused(delete(client, meeting, selected)) == (409, "upload_selected", "Deselect this file and save the draft, then delete it.")
    put(app, meeting, 1, status="temporary")
    put(app, meeting, 2, status="failed")
    put(app, meeting, 3)
    put(app, meeting, 4, owner_id="owner_other")
    put(app, other, 5)
    # A file that a run of another meeting was given, asked for through this meeting, is that meeting's.
    given = with_files(client, create(client), [("given.txt", "Terms.")])
    started(client, given, False)
    missing = (404, "not_found", "File not found")
    for upload_id in ("upload_4", "upload_5", "upload_none", given["draft"]["selected_attachment_ids"][0]):
        assert refused(delete(client, meeting, upload_id)) == missing, upload_id
    first = command()
    for upload_id, body in (("upload_1", command()), ("upload_2", command()), ("upload_3", first)):
        answer = delete(client, meeting, upload_id, **body)
        gone = answer.json()
        assert (answer.status_code, gone["id"], gone["status"], gone["filename"], gone["byte_size"]) == (200, upload_id, "purged", "", 0), answer.text
    # The same command gives its first answer again, for that file alone, and another one finds nothing.
    assert delete(client, meeting, "upload_3", **first).json() == answer.json() and refused(delete(client, meeting, "upload_3")) == missing
    assert refused(delete(client, meeting, selected, **first))[:2] == (409, "command_conflict")
    assert [item["id"] for item in client.get(f"/api/meetings/{meeting['id']}/uploads").json()["items"]] == [selected]
    with app.state.session_factory() as session:
        kept = {row.id for row in session.scalars(select(Upload).where(Upload.status == "ready"))}
    assert {"upload_4", "upload_5", selected} < kept and not {"upload_1", "upload_2", "upload_3"} & kept


def test_a_deleted_file_leaves_its_text_and_name_nowhere_and_its_hash_only_in_an_earlier_preflight(app, client):
    words, name = "SUPPLIER-TERMS-SENTINEL: the terms that the owner takes back.", "sentinel-name.txt"
    meeting = create(client)
    stored = upload(client, meeting, words, name)
    sent, record = stored.request.headers["x-command-id"], stored.json()
    meeting = saved(client, meeting, selected_attachment_ids=[record["id"]])
    quote = preflight(client, meeting, council=False).json()
    assert [item["sha256"] for item in quote["input_manifest"]] == [record["sha256"]]
    meeting = saved(client, meeting, selected_attachment_ids=[])
    assert delete(client, meeting, record["id"]).status_code == 200

    def holding(value: str) -> dict:
        with app.state.session_factory() as session:
            tables = {table.name: json.dumps([[str(cell) for cell in row] for row in session.execute(table.select())]) for table in Base.metadata.sorted_tables}
        return {table: content.count(value) for table, content in tables.items() if value in content}

    assert holding("SUPPLIER-TERMS-SENTINEL") == {} and holding(name) == {}
    assert holding(record["sha256"]) == {"preflights": 1, "commands": 1}
    with app.state.session_factory() as session:
        assert session.scalar(select(Command.command_type).where(Command.result.cast(Text).contains(record["sha256"]))) == "preflight"
    # The upload's own command is gone with the file.
    again = client.post(f"/api/meetings/{meeting['id']}/uploads", content=words.encode(), headers=dict(stored.request.headers))
    assert refused(again) == (410, "command_resource_gone", "The original command's meeting or file was deleted") and client.get(f"/api/commands/{sent}").json()["outcome"] == "gone"


def test_no_draft_or_follow_up_selects_a_file_that_was_deleted(app, client):
    meeting = create(client)
    run = started(client, meeting, False)
    gone = upload(client, meeting, "Terms that another tab still lists.", "gone.txt").json()["id"]
    assert delete(client, meeting, gone).status_code == 200
    chosen = {**meeting["draft"], "selected_attachment_ids": [gone]}
    told = (409, "input_scope_invalid", "This draft selects a file that was deleted. Deselect it, then save the draft.")
    assert refused(client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(expected_revision=1, brief=chosen))) == told
    follow = command(parent_run_id=run["id"], expected_draft_revision=1, brief=chosen)
    assert refused(client.post(f"/api/meetings/{meeting['id']}/follow-ups", json=follow)) == told
    with app.state.session_factory() as session:
        assert (session.get(Draft, meeting["id"]).revision, session.get(Draft, meeting["id"]).payload["selected_attachment_ids"]) == (1, [])
    assert saved(client, meeting, title="Saved without it")["draft_revision"] == 2


def test_a_file_deleted_while_it_is_still_uploading_is_not_brought_back(app, client, monkeypatch):
    from starlette.requests import Request
    meeting, real, answers = create(client), Request.stream, []

    async def stream(request):
        if request.url.path.endswith("/uploads") and not answers:
            with app.state.session_factory() as session:
                reserved = session.scalar(select(Upload.id))
            answers.append(delete(TestClient(app), meeting, reserved).status_code)
        async for chunk in real(request):
            yield chunk

    monkeypatch.setattr(Request, "stream", stream)
    answer = upload(client, meeting, "Terms that arrive too late.")
    assert answers == [200] and refused(answer) == (422, "upload_reservation_expired", "Upload is unusable; validation failed, or the file or its meeting was deleted")
    with app.state.session_factory() as session:
        row = session.scalar(select(Upload))
        assert (row.status, row.canonical_text, row.filename, row.sha256, row.byte_size) == ("purged", None, "", None, 0)
    assert client.get(f"/api/meetings/{meeting['id']}/uploads").json()["items"] == []
