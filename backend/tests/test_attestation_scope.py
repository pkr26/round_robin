"""Owner attestations cite only their option's own passages and passages tied to no option (tests-slice-1-6).

The assessments route (api/assessments.py) offers a requirement of an option, and accepts for an attestation of either
target, only the passages in that option's scope: the quote passages its own quote lines cite, copies of them imported
into a follow-up, and the passages tied to no option (an upload's or a retrieved page's, and copies of them). Any other
passage of the run is refused with 422 attestation_reference_out_of_scope and nothing is saved (docs/adr/0022). The
registered check is test_register_decisions.py::test_an_offers_attestation_offers_and_accepts_only_its_own_and_neutral_passages.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import itertools
from types import SimpleNamespace
from uuid import uuid4
import warnings

from hypothesis import HealthCheck, event, given, settings, strategies as st
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import SAWarning

from backend.tests.register.register_support import (OWNER, api_client, attestation_meeting, drain, factory, make_factory,  # noqa: F401
                                                      meeting_brief, option_passages)
from round_robin.api.assessments import attestation_scope, passage_options
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.claim_models import ReuseRecord
from round_robin.database.models import Command, Event, EvidenceRecord, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue
from round_robin.research.reuse import import_parent_items, selected_parent_manifest


REFUSED = (422, "attestation_reference_out_of_scope")


def attest(client, run_id: str, *, option_id: str, references, target_type: str = "requirement", command_id: str | None = None):
    """POST the owner's attestation for this option's first target of target_type, at the run's current version."""
    page = client.get(f"/api/runs/{run_id}/assessments").json()
    target = next(item for item in page["targets"] if item["target_type"] == target_type and item["option_id"] == option_id)
    return client.post(f"/api/runs/{run_id}/assessments", json={
        "command_id": command_id or str(uuid4()), "expected_run_version": page["run_version"], "target_type": target_type,
        "option_id": option_id, "requirement_id": target["requirement_id"], "target_hash": target["target_hash"],
        "reference_ids": list(references), "result": "supported" if target_type == "option_costs" else "pass", "valid_until": None,
        "attestation": "I checked the cited passages myself for exactly this option and requirement."})


def outcome(response) -> tuple[int, str | None]:
    return response.status_code, response.json().get("error", {}).get("code")


def offered(client, run_id: str) -> dict[str, set[str]]:
    """The passages each option's requirement targets offer (every requirement of an option offers the same ones)."""
    targets = [item for item in client.get(f"/api/runs/{run_id}/assessments").json()["targets"] if item["target_type"] == "requirement"]
    by_option = {}
    for item in targets:
        by_option.setdefault(item["option_id"], []).append(set(item["reference_ids"]))
    assert all(len({frozenset(refs) for refs in lists}) == 1 for lists in by_option.values()), by_option
    return {option_id: lists[0] for option_id, lists in by_option.items()}


def saved_state(factory, run_id: str):
    with factory() as session:
        run = session.get(Run, run_id)
        return (run.version, run.report_version, deepcopy(run.configuration.get("evidence_assessments", [])),
                session.scalar(select(func.count()).select_from(Command)), session.scalar(select(func.count()).select_from(ReportVersion)),
                session.scalar(select(func.count()).select_from(Event).where(Event.run_id == run_id)),
                sum(session.scalars(select(Step.calls).where(Step.run_id == run_id))),
                {row.id: deepcopy(row.content) for row in session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run_id))})


def follow_up(factory, parent_id: str, *, suffix: str, picks, run_it: bool = True) -> str:
    """Start a follow-up of parent_id in its meeting on the same brief, importing the parent's passages picks through the
    functions the Start route calls (research/reuse.py selected_parent_manifest and import_parent_items), then run it."""
    with factory() as session, session.begin():
        parent = session.get(Run, parent_id)
        rows = {row.id: row for row in session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == parent_id))}
        session.add(PreflightRecord(id=f"preflight_{suffix}", meeting_id=parent.meeting_id, owner_id=parent.owner_id, draft_revision=1,
                                    draft_hash="a" * 64, configuration_hash="b" * 64, payload={}, expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        configuration = {**run_configuration(Settings(), "simulated"), "input_manifest": deepcopy(parent.configuration.get("input_manifest", []))}
        child = Run(id=f"run_{suffix}", meeting_id=parent.meeting_id, owner_id=parent.owner_id, parent_run_id=parent.id, preflight_id=f"preflight_{suffix}",
                    input_snapshot=deepcopy(parent.input_snapshot), configuration=configuration, initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(child)
        session.flush()
        selections = [{"kind": "evidence", "id": reference, "version": 1, "sha256": rows[reference].sha256} for reference in picks]
        manifest = selected_parent_manifest(session, SimpleNamespace(parent_run_id=parent.id, meeting_id=parent.meeting_id), parent.owner_id, selections)
        child.configuration = {**child.configuration, "reuse_manifest": import_parent_items(session, child, manifest)}
        enqueue(session, child)
    if run_it:
        drain(factory)
    return f"run_{suffix}"


def copies(factory, run_id: str) -> dict[str, str]:
    """Each passage the run imported: the parent passage's ID -> its copy's ID in this run."""
    with factory() as session:
        return dict(session.execute(select(ReuseRecord.parent_id, ReuseRecord.child_id).where(ReuseRecord.run_id == run_id, ReuseRecord.kind == "evidence")).all())


# --- refused: another option's passage, for either target ----------------------------------------------------------

@pytest.mark.parametrize("target_type", ["requirement", "option_costs"])
@pytest.mark.parametrize("citation", ["the rival's quote alone", "every own source and the rival's quote", "the status quo's quote",
                                      "the rival's expired quote"])
def test_another_options_passage_is_refused_for_either_target_and_nothing_is_saved(factory, tmp_path, target_type, citation):
    """Option A's attestation cannot cite Option B's or the status quo's quote passage, alone or beside every source of its
    own, as a requirement's basis or as corroboration of its costs. The refusal comes before the expiry and completeness
    checks, commits nothing and calls no provider, so the same command is refused again."""
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    meeting = attestation_meeting(factory, valid_until={"option_b": yesterday} if "expired" in citation else None)
    own, neutral = option_passages(factory, meeting.run_id)
    rival = sorted(own["option_status_quo" if "status quo" in citation else "option_b"])[0]
    references = [*sorted(own["option_a"]), rival] if citation.startswith("every") else [rival]
    before = saved_state(factory, meeting.run_id)
    with api_client(factory, tmp_path) as client:
        command_id = str(uuid4())
        response = attest(client, meeting.run_id, option_id="option_a", references=references, target_type=target_type, command_id=command_id)
        assert outcome(response) == REFUSED, response.text
        assert response.json()["error"]["command_outcome"] == "not_committed"
        assert outcome(attest(client, meeting.run_id, option_id="option_a", references=references, target_type=target_type, command_id=command_id)) == REFUSED
    assert saved_state(factory, meeting.run_id) == before


def test_a_brief_option_needs_a_citation_and_an_undecodable_passage_answers_503_and_saves_nothing(factory, tmp_path):
    """An attestation on a brief's option cites at least one passage, and the 422 names the field. A passage whose saved JSON does not
    decode makes both routes answer 503 saved_result_unavailable, never a bare 500 (rd-9-owner-attestations)."""
    meeting = attestation_meeting(factory)
    own, _ = option_passages(factory, meeting.run_id)
    path = f"/api/runs/{meeting.run_id}/assessments"
    with api_client(factory, tmp_path) as client:
        page = client.get(path).json()
        target = next(item for item in page["targets"] if item["target_type"] == "requirement" and item["option_id"] == "option_a")
        body = {"command_id": str(uuid4()), "expected_run_version": page["run_version"], "target_type": "requirement", "option_id": "option_a",
                "requirement_id": target["requirement_id"], "target_hash": target["target_hash"], "reference_ids": sorted(own["option_a"])[:1], "result": "pass",
                "attestation": "I checked the cited passage myself for exactly this option.", "valid_until": None}
        bare = client.post(path, json={**body, "reference_ids": []})
        assert bare.status_code == 422 and [field["location"] for field in bare.json()["error"]["fields"]] == [["body", "reference_ids"]], bare.text
        with factory.begin() as session:
            session.execute(text("UPDATE evidence SET content = '{' WHERE id = :id"), {"id": body["reference_ids"][0]})

        def counts():
            with factory() as session:
                run = session.get(Run, meeting.run_id)
                return (run.version, run.report_version, run.event_sequence, len(run.configuration.get("evidence_assessments", [])),
                        *(session.scalar(select(func.count()).select_from(model)) for model in (Command, ReportVersion, Event)))

        before = counts()
        answers = (client.get(path), client.post(path, json=body))
        assert [outcome(answer) for answer in answers] == [(503, "saved_result_unavailable")] * 2 and counts() == before


# --- accepted: the option's own passages and passages tied to no option ------------------------------------------------

def test_own_and_untied_passages_are_offered_and_accepted_and_reach_the_report(factory, tmp_path):
    meeting = attestation_meeting(factory)
    own, neutral = option_passages(factory, meeting.run_id)
    assert len(neutral) == 1 and all(own.values())
    with api_client(factory, tmp_path) as client:
        page = client.get(f"/api/runs/{meeting.run_id}/assessments").json()
        for target in page["targets"]:
            expected = own[target["option_id"]] | (neutral if target["target_type"] == "requirement" else set())
            assert set(target["reference_ids"]) == expected, target["label"]
        requirement = attest(client, meeting.run_id, option_id="option_a", references=[*sorted(own["option_a"]), *neutral])
        assert requirement.status_code == 201, requirement.text
        survey_only = attest(client, meeting.run_id, option_id="option_status_quo", references=sorted(neutral))
        assert survey_only.status_code == 201, survey_only.text
        costs = attest(client, meeting.run_id, option_id="option_b", references=[*sorted(own["option_b"]), *neutral], target_type="option_costs")
        assert costs.status_code == 201, costs.text
        report = client.get(f"/api/runs/{meeting.run_id}/report").json()
    receipts = {(item["target_type"], item["option_id"]): item for item in report["evidence_assessments"]}
    assert set(receipts[("requirement", "option_a")]["reference_ids"]) == own["option_a"] | neutral
    assert set(receipts[("requirement", "option_status_quo")]["reference_ids"]) == neutral
    assert set(receipts[("option_costs", "option_b")]["reference_ids"]) == own["option_b"] | neutral
    for option_id, cited in (("option_a", own["option_a"] | neutral), ("option_status_quo", neutral)):
        row = next(item for item in report["comparison"] if item["option_id"] == option_id)
        verdict = next(item for item in row["constraint_results"] if item["requirement_id"] == receipts[("requirement", option_id)]["requirement_id"])
        assert verdict["method"] == "human" and set(verdict["basis_refs"]) == cited


def test_an_expired_own_quote_stays_in_scope_but_is_neither_offered_nor_accepted(factory, tmp_path):
    """Scope and freshness are separate rules: Option A's expired quote is its own, so citing it is refused as expired
    (409 assessment_quote_expired), never as out of scope, and it is not offered for a requirement."""
    yesterday = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    meeting = attestation_meeting(factory, valid_until={"option_a": yesterday})
    own, neutral = option_passages(factory, meeting.run_id)
    with api_client(factory, tmp_path) as client:
        assert offered(client, meeting.run_id)["option_a"] == neutral
        response = attest(client, meeting.run_id, option_id="option_a", references=[sorted(own["option_a"])[0]])
        assert outcome(response) == (409, "assessment_quote_expired"), response.text


def test_a_quote_source_two_options_share_is_in_both_their_scopes(factory, tmp_path):
    """One quote covering the upfront price of both offers is both offers' own passage, and still not the status quo's."""
    body = meeting_brief().model_dump(mode="json")
    for option in body["options"]:
        for line in option["cost_components"]:
            line["source_ref"] = "quote_shared" if line["kind"] == "upfront" and option["role"] == "candidate" else f"quote_{option['id']}_{line['id']}"
    meeting = attestation_meeting(factory, brief=body, upload=None)
    own, neutral = option_passages(factory, meeting.run_id)
    shared = own["option_a"] & own["option_b"]
    assert len(shared) == 1 and not neutral
    with api_client(factory, tmp_path) as client:
        scopes = offered(client, meeting.run_id)
        assert scopes == {"option_a": own["option_a"], "option_b": own["option_b"], "option_status_quo": own["option_status_quo"]}
        assert attest(client, meeting.run_id, option_id="option_a", references=shared).status_code == 201
        assert attest(client, meeting.run_id, option_id="option_b", references=shared).status_code == 201
        assert outcome(attest(client, meeting.run_id, option_id="option_status_quo", references=shared)) == REFUSED


# --- follow-ups: an imported copy keeps its original's option ----------------------------------------------------------

def test_an_imported_quote_keeps_its_option_through_each_follow_up(factory, tmp_path):
    parent = attestation_meeting(factory, suffix="parent").run_id
    own, neutral = option_passages(factory, parent)
    picks = [sorted(own["option_a"])[0], sorted(own["option_b"])[0], *neutral]
    child = follow_up(factory, parent, suffix="child", picks=picks)
    copy_a, copy_b, copy_survey = (copies(factory, child)[reference] for reference in picks)
    child_own, untied = option_passages(factory, child)
    native_untied = untied - {copy_a, copy_b, copy_survey}
    assert len(native_untied) == 1, "the child selects the same site survey, which becomes its own passage"
    with api_client(factory, tmp_path) as client:
        assert offered(client, child) == {"option_a": child_own["option_a"] | native_untied | {copy_a, copy_survey},
                                          "option_b": child_own["option_b"] | native_untied | {copy_b, copy_survey},
                                          "option_status_quo": child_own["option_status_quo"] | native_untied | {copy_survey}}
        assert outcome(attest(client, child, option_id="option_a", references=[copy_b])) == REFUSED
        assert outcome(attest(client, child, option_id="option_a", references=[copy_a, copy_b], target_type="option_costs")) == REFUSED
        assert attest(client, child, option_id="option_a", references=[copy_a, copy_survey]).status_code == 201
        assert attest(client, child, option_id="option_b", references=[copy_b]).status_code == 201
    # A copy of a copy still belongs to the option of the quote it was first copied from.
    grandchild = follow_up(factory, child, suffix="grandchild", picks=[copy_a, copy_b, copy_survey])
    second = copies(factory, grandchild)
    with api_client(factory, tmp_path) as client:
        scopes = offered(client, grandchild)
        assert second[copy_a] in scopes["option_a"] and second[copy_a] not in scopes["option_b"] | scopes["option_status_quo"]
        assert second[copy_b] in scopes["option_b"] and second[copy_b] not in scopes["option_a"] | scopes["option_status_quo"]
        assert all(second[copy_survey] in refs for refs in scopes.values())
        assert outcome(attest(client, grandchild, option_id="option_b", references=[second[copy_a]])) == REFUSED


def test_a_follow_up_that_never_prepared_its_evidence_still_traces_its_imports(factory):
    """A follow-up stopped before evidence preparation has no quote passage of its own (its brief still cites the owner's
    aliases), and its imported copies keep their originals' options."""
    parent = attestation_meeting(factory, suffix="parent").run_id
    own, neutral = option_passages(factory, parent)
    picks = [sorted(own["option_a"])[0], *neutral]
    child = follow_up(factory, parent, suffix="queued", picks=picks, run_it=False)
    copy_a, copy_survey = (copies(factory, child)[reference] for reference in picks)
    with factory() as session:
        run = session.get(Run, child)
        assert "resolved_brief" not in run.configuration and run.status == "queued"
        assert passage_options(session, run, [copy_a, copy_survey]) == {copy_a: frozenset({"option_a"}), copy_survey: None}


@pytest.mark.parametrize("damage", ["no parent recorded", "parent missing", "parent in another meeting", "its own parent", "record names another run"])
def test_an_import_whose_original_cannot_be_traced_is_in_no_scope(factory, tmp_path, damage):
    parent = attestation_meeting(factory, suffix="parent").run_id
    stranger = attestation_meeting(factory, suffix="stranger", upload=None).run_id
    own, neutral = option_passages(factory, parent)
    picks = [sorted(own["option_a"])[0], *neutral]
    child = follow_up(factory, parent, suffix="child", picks=picks)
    copy_a, copy_survey = (copies(factory, child)[reference] for reference in picks)
    with factory.begin() as session:
        run = session.get(Run, child)
        records = list(session.scalars(select(ReuseRecord).where(ReuseRecord.run_id == child)))
        if damage == "no parent recorded":
            run.parent_run_id = None
        elif damage == "parent missing":
            run.parent_run_id = "run_deleted"
        elif damage == "parent in another meeting":
            run.parent_run_id = stranger
            for record in records:
                record.parent_run_id = stranger
        elif damage == "its own parent":
            run.parent_run_id = child
            for record in records:
                record.parent_run_id = child
        else:
            next(record for record in records if record.child_id == copy_a).parent_run_id = stranger
    untraced = {copy_a, copy_survey} if damage != "record names another run" else {copy_a}
    with factory() as session, warnings.catch_warnings():
        # A run with no parent ID is not looked up: SQLAlchemy warns that loading a NULL identity may raise in a future release.
        warnings.simplefilter("error", SAWarning)
        found = passage_options(session, session.get(Run, child), [copy_a, copy_survey])
    assert found == {reference: frozenset() if reference in untraced else {copy_a: frozenset({"option_a"}), copy_survey: None}[reference]
                     for reference in (copy_a, copy_survey)}
    with api_client(factory, tmp_path) as client:
        assert all(not untraced & refs for refs in offered(client, child).values())
        for reference in untraced:
            assert outcome(attest(client, child, option_id="option_a", references=[reference])) == REFUSED


# --- properties ----------------------------------------------------------------------------------------------------

POOL = ("option_a", "option_b", "option_c", "option_d", "option_status_quo")
#: How a follow-up's link to its parent can be damaged; each damage leaves the follow-up's imports untraceable, and
#: "named" leaves only its first import untraceable.
DAMAGE = ("no parent", "missing", "other meeting", "cycle", "named")


@st.composite
def lineages(draw):
    """A run and up to three follow-ups. Each run has options, quote passages cited by any set of its options (none: a
    quote no line cites), passages tied to no option, and copies of any of its parent's passages; a follow-up may never
    have prepared its evidence, and its link to its parent may be damaged."""
    levels = []
    for index in range(draw(st.integers(0, 3)) + 1):
        options = draw(st.lists(st.sampled_from(POOL), min_size=1, max_size=len(POOL), unique=True))
        prepared = index == 0 or draw(st.integers(0, 4)) > 0
        quotes = draw(st.lists(st.frozensets(st.sampled_from(options)), max_size=6)) if prepared else []
        untied = draw(st.integers(0, 3)) if prepared else 0
        parent_size = levels[-1]["size"] if levels else 0
        imports = draw(st.lists(st.integers(0, parent_size - 1), unique=True, max_size=parent_size)) if parent_size else []
        damage = draw(st.sampled_from((None,) * 5 + DAMAGE)) if index else None
        levels.append({"options": options, "prepared": prepared, "quotes": quotes, "untied": untied, "imports": imports, "damage": damage,
                       "size": len(quotes) + untied + len(imports)})
    return levels


EXAMPLE = itertools.count()


def build_lineage(factory, levels):
    """Write the lineage's runs and import records; return each run's ID and its passages' expected options."""
    n = next(EXAMPLE)
    meeting, other = f"meeting_lineage_{n}", f"meeting_lineage_{n}_other"
    runs, truths = [], []
    with factory.begin() as session:
        if session.get(Owner, OWNER) is None:
            session.add(Owner(id=OWNER))
        session.add_all([Meeting(id=meeting, owner_id=OWNER, title="Lineage"), Meeting(id=other, owner_id=OWNER, title="Other")])
        session.flush()

        def add_run(identity, meeting_id, parent_run_id, configuration):
            session.add(PreflightRecord(id=f"preflight_{identity}", meeting_id=meeting_id, owner_id=OWNER, draft_revision=1, draft_hash="a" * 64,
                                        configuration_hash="b" * 64, payload={}, expires_at=utcnow() + timedelta(minutes=10)))
            session.flush()
            session.add(Run(id=identity, meeting_id=meeting_id, owner_id=OWNER, parent_run_id=parent_run_id, preflight_id=f"preflight_{identity}",
                            input_snapshot={"options": []}, configuration=configuration, initial_admission_expires_at=utcnow(), status="completed"))
            session.flush()

        stranger = f"run_lineage_{n}_stranger"
        add_run(stranger, other, None, {})
        for index, level in enumerate(levels):
            identity = f"run_lineage_{n}_{index}"
            parent = runs[-1] if runs else None
            link = {"no parent": None, "missing": f"run_lineage_{n}_gone", "other meeting": stranger, "cycle": identity}.get(level["damage"], parent)
            truth, entries = {}, {option: [] for option in level["options"]}
            for k, owners in enumerate(level["quotes"]):
                reference = f"quote_{n}_{index}_{k}"
                truth[reference] = frozenset(owners)
                for option in sorted(owners):
                    entries[option].append(reference)
            truth.update({f"untied_{n}_{index}_{k}": None for k in range(level["untied"])})
            configuration = {}
            if level["prepared"]:
                facts = ("cost_components", "tax_rates", "exchange_rates")
                brief = {"options": [{"id": option, **{key: [{"source_ref": reference} for j, reference in enumerate(entries[option]) if j % 3 == slot]
                                                         for slot, key in enumerate(facts)}} for option in level["options"]]}
                configuration = {"resolved_brief": brief, "source_aliases": {f"alias_{k}": f"quote_{n}_{index}_{k}" for k in range(len(level["quotes"]))}}
            add_run(identity, meeting, link, configuration)
            parent_passages = list(truths[-1]) if truths else []
            for position, k in enumerate(level["imports"]):
                reference, original = f"copy_{n}_{index}_{k}", parent_passages[k]
                named = {"other meeting": stranger, "cycle": identity}.get(level["damage"], parent)
                if level["damage"] == "named" and position == 0:
                    named = stranger
                session.add(ReuseRecord(id=f"reuse_{reference}", run_id=identity, meeting_id=meeting, owner_id=OWNER, parent_run_id=named,
                                        parent_id=original, parent_version=1, parent_sha256="c" * 64, child_id=reference, kind="evidence"))
                broken = level["damage"] in {"no parent", "missing", "other meeting", "cycle"} or (level["damage"] == "named" and position == 0)
                truth[reference] = frozenset() if broken else truths[-1][original]
            session.flush()
            runs.append(identity)
            truths.append(truth)
    return runs, truths


@settings(max_examples=400, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(levels=lineages())
def test_property_every_passage_is_placed_with_the_options_of_the_quote_it_came_from(factory, levels):
    """passage_options agrees with the lineage's own record of every passage: a quote with the options that cite it, a
    passage tied to no option with None, and a copy with its original's options through any chain of follow-ups, or with
    no option when a link of that chain is damaged. No option's scope holds a passage that belongs only to other options.
    The examples share one database (the fixture is made once per test), each under its own IDs."""
    runs, truths = build_lineage(factory, levels)
    copied = [(reference, owners) for truth in truths for reference, owners in truth.items() if reference.startswith("copy_")]
    event(f"follow-ups: {len(levels) - 1}")
    event(f"damaged links: {sorted({level['damage'] for level in levels if level['damage']}) or 'none'}")
    event(f"a copy placed with its original's options: {any(owners for _, owners in copied)}")
    event(f"a copy that cannot be traced: {any(owners == frozenset() for _, owners in copied)}")
    event(f"a copy of a copy: {any(list(truths[index - 1])[k].startswith('copy_') for index, level in enumerate(levels) if index for k in level['imports'])}")
    event(f"a quote of several options: {any(owners and len(owners) > 1 for truth in truths for owners in truth.values())}")
    with factory() as session:
        for identity, truth in zip(runs, truths, strict=True):
            found = passage_options(session, session.get(Run, identity), list(truth))
            assert found == truth
            for option in POOL:
                scope = attestation_scope(found, option)
                assert scope == {reference for reference, owners in truth.items() if owners is None or option in owners}
                assert not {reference for reference in scope if truth[reference] is not None and option not in truth[reference]}


@st.composite
def shared_briefs(draw):
    """meeting_brief with up to four offers and the status quo, and with or without an uploaded survey tied to no offer.
    Each option's lines cite one source each or one source together (as sample_brief's do), and any line may instead cite
    the quote that its kind of line shares across options, so options often share a quote. A shared quote has at most one
    line of each option, which keeps its passage under plan_input_evidence's 2,000 characters."""
    body = meeting_brief().model_dump(mode="json")
    template = deepcopy(body["options"][0])
    for letter in "cd"[:draw(st.integers(0, 2))]:
        body["options"].insert(-1, {**deepcopy(template), "id": f"option_{letter}", "label": f"Option {letter.upper()}"})
    for option in body["options"]:
        together = draw(st.booleans())
        for line in option["cost_components"]:
            own = f"quote_{option['id']}" if together else f"quote_{option['id']}_{line['id']}"
            line["source_ref"] = draw(st.sampled_from((own, own, f"quote_shared_{line['kind']}")))
    return body, draw(st.booleans())


@settings(max_examples=12, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=shared_briefs(), data=st.data())
def test_property_the_route_offers_and_accepts_exactly_the_options_own_and_untied_passages(tmp_path_factory, case, data):
    """Through the real route, on meetings whose offers share quotes at random: each requirement offers exactly its
    option's own passages and those tied to no option, and a single cited passage is accepted exactly when it is one of
    them, otherwise refused as out of scope."""
    body, with_upload = case
    directory = tmp_path_factory.mktemp("route")
    made = make_factory(directory / "db")
    try:
        meeting = attestation_meeting(made, brief=body, upload=None if not with_upload else "Owner's survey: two benches, forty labels a day.")
        own, neutral = option_passages(made, meeting.run_id)
        passages = sorted(set().union(neutral, *own.values()))
        event(f"options: {len(own)}")
        event(f"a quote of several options: {any(sum(reference in refs for refs in own.values()) > 1 for reference in passages)}")
        with api_client(made, directory) as client:
            assert offered(client, meeting.run_id) == {option_id: refs | neutral for option_id, refs in own.items()}
            for option_id in data.draw(st.lists(st.sampled_from(sorted(own)), min_size=1, max_size=3, unique=True)):
                reference = data.draw(st.sampled_from(passages))
                response = attest(client, meeting.run_id, option_id=option_id, references=[reference])
                expected = 201 if reference in own[option_id] | neutral else 422
                event(f"a single citation {'accepted' if expected == 201 else 'refused'}")
                assert response.status_code == expected, (option_id, reference, response.text)
                if expected == 422:
                    assert outcome(response) == REFUSED
    finally:
        made.kw["bind"].dispose()
