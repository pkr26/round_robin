from datetime import timedelta
from hashlib import sha256
import json
from threading import Event, Lock

import httpx
from pydantic import ValidationError
import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_providers import output, response_for
from backend.tests.test_study_runner import evidence_file, funded_study, mock_registry
from experiments.journal import Journal
from experiments.study_runner import EvidenceFile, FrozenStudyManifest, FundedStudyRunner, StudyApproval, set_spending_lock
from round_robin.providers.http import HTTPProvider


def _study_case(approval, manifest, *, brief=None, snapshots=None):
    raw = manifest.model_dump(mode="json")
    case = raw["tasks"][0]
    if brief is not None:
        valid_refs = {snapshot["id"] for snapshot in case["checked_snapshots"]}
        for option in brief["options"]:
            for line in option["cost_components"]:
                if line["source_ref"] not in valid_refs:
                    line["source_ref"] = case["checked_snapshots"][0]["id"]
        case["brief"] = brief
    if snapshots is not None:
        case["checked_snapshots"] = snapshots
    manifest = FrozenStudyManifest.model_validate(raw)
    file = evidence_file(approval.manifest.path.parent / "audit-synthetic-manifest.json", raw)
    return approval.model_copy(update={"manifest": EvidenceFile.model_validate(file)}), manifest


def _execute(funded, respond=None, *, workflow="independent_review", brief=None, snapshots=None, clock=None):
    _, (approval, manifest, configuration) = funded
    if brief is not None or snapshots is not None:
        approval, manifest = _study_case(approval, manifest, brief=brief, snapshots=snapshots)
    packets = []
    if respond is None:
        registry, packets = mock_registry(configuration, cite_peers=True)
    else:
        def adapter(provider):
            def send(request):
                body = json.loads(request.content)
                if provider == "openai":
                    encoded = body["input"][0]["content"]
                elif provider == "anthropic":
                    encoded = body["messages"][0]["content"]
                else:
                    encoded = body["contents"][0]["parts"][0]["text"]
                request_packet = json.loads(encoded)
                packets.append({"provider": provider, "packet": request_packet})
                # Each responder supplies its study-specific evidence and
                # issues; the shared adapter fixture's sample assessments do
                # not describe these arbitrary study briefs.
                base = {**output(), "reference_ids": [], "constraints": [], "recommendation_option_id": None,
                        "audit_passed": True if request_packet["stage"] == "audit" else None}
                result = respond(provider, request_packet, base)
                return result if isinstance(result, httpx.Response) else httpx.Response(200, json=response_for(provider, result))

            return HTTPProvider(provider, {**configuration.model_dump(mode="json"), "mode": "live"},
                                transport=httpx.MockTransport(send), api_key="synthetic-study-key")

        registry = {provider: adapter(provider) for provider in ("openai", "anthropic", "google")}
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=registry, sleeper=lambda _: None)
        if clock is not None:
            runner.ledger.clock = clock
        trial = next(item for item in runner.plan if item.workflow == workflow and item.task_id == manifest.tasks[0].task_id and item.primary)
        outcome = runner.execute_trial(trial)
    return outcome, packets


def _choice(packet, base, option="option_a"):
    return {**base, "recommendation_option_id": option if packet["stage"] in {"proposal", "synthesis", "revision"} else None,
            "reference_ids": packet["allowed_reference_ids"][:1]}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-1")
def test_experiments_debate_runner_1(funded_study):
    outcome, calls = _execute(funded_study, workflow="bounded_debate")
    openings = [item for item in calls if item["packet"]["stage"] == "proposal"]
    critiques = [item for item in calls if item["packet"]["stage"] == "critique"]
    assert len(openings) == len(critiques) == 3 and outcome["status"] == "completed"
    if all(any(peer["stage"] == "proposal" and peer["provider"] == item["provider"]
               for peer in item["packet"]["peer_outputs"]) for item in critiques):
        raise AuditBehaviorFailure("experiments-debate-runner-1", "Every critic sees their own labelled proposal as a critique input")
    assert all(all(peer.get("provider") != item["provider"] for peer in item["packet"]["peer_outputs"]) for item in critiques)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-4")
def test_experiments_debate_runner_4(funded_study):
    brief = complete_brief().model_dump(mode="json")
    brief.update(deadline=None, budget="1700")
    brief["hard_requirements"] = [
        {**item, "threshold": "1700"} for item in brief["hard_requirements"] if item["metric"] == "total_cost"
    ]

    def ignore_hard_limit(_provider, packet, base):
        return _choice(packet, base, "option_b")

    outcome, calls = _execute(funded_study, ignore_hard_limit, brief=brief)
    assert any(call["packet"]["stage"] == "audit" for call in calls)
    public = json.loads(outcome["public_text"])
    over_budget = next(row for row in public["comparison"] if row["option_id"] == "option_b")
    assert over_budget["total"] == "1840.00" and any(row["result"] == "fail" for row in over_budget["constraint_results"])
    recommendation = public["recommendation"] or {}
    if outcome["status"] == "completed" and recommendation.get("recommendation_option_id") == "option_b":
        raise AuditBehaviorFailure("experiments-debate-runner-4", "The gradeable study answer recommends an option its comparison proves infeasible")
    assert recommendation.get("recommendation_option_id") != "option_b"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-7")
def test_experiments_debate_runner_7(funded_study):
    literal = "The supplier audit fee remains 150 USD."

    def request_quote(_provider, packet, base):
        return {**_choice(packet, base), "summary": literal}

    outcome, _ = _execute(funded_study, request_quote)
    written = json.loads(outcome["public_text"])
    original = next(row for row in outcome["stage_records"] if row["stage"] == "synthesis")
    assert original["output"]["summary"] == literal
    public_summary = written["recommendation"]["summary"]
    if public_summary != literal and "supplier" in public_summary and "fee remains 150 USD" in public_summary:
        raise AuditBehaviorFailure("experiments-debate-runner-7", "Anonymization rewrites an ordinary supplier audit fee description")
    assert public_summary == literal


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-8")
def test_experiments_debate_runner_8(funded_study):
    stale_summary = "The first offer review identified the missing setup fee."

    def re_audit_unavailable(_provider, packet, base):
        choice = _choice(packet, base)
        if packet["role"] == "synthesis":
            return {**choice, "recommendation_option_id": "option_b"}
        if packet["role"] == "audit":
            return {**choice, "summary": stale_summary, "audit_passed": False,
                    "critical_defects": ["Option B omitted the setup fee."]}
        if packet["role"] == "synthesis_correction":
            return {**choice, "summary": "The corrected proposal uses Option A.",
                    "objection_responses": [
                        {"objection_id": item["id"], "disposition": "answered", "response": "Changed to Option A.",
                         "reference_ids": packet["allowed_reference_ids"][:1]} for item in packet["open_objections"]
                    ]}
        if packet["role"] == "audit_correction":
            return httpx.Response(503, json={"error": "synthetic unavailability"})
        return choice

    outcome, calls = _execute(funded_study, re_audit_unavailable)
    assert any(call["packet"]["role"] == "audit_correction" for call in calls)
    public = json.loads(outcome["public_text"])
    assert public["recommendation"]["recommendation_option_id"] == "option_a"
    if (public["audit_findings"] or {}).get("summary") == stale_summary:
        raise AuditBehaviorFailure("experiments-debate-runner-8", "The unavailable re-audit leaves the first audit attached to the revised answer")
    assert public["audit_findings"] is None or public["audit_findings"].get("audit_passed") is None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-9")
def test_experiments_debate_runner_9(funded_study):
    def use_checked_quote(_provider, packet, base):
        choice = _choice(packet, base)
        if packet["stage"] != "proposal":
            return choice
        passage = packet["evidence"][0]
        assert passage["checked_by"] == "synthetic-test-author"
        return {**choice, "claims": [
            {"alias": "new_claim_1", "proposition": "The supplied quote states an upfront charge.",
             "kind": "fact", "evidence_status": "supported", "reference_ids": [passage["id"]]},
        ]}

    outcome, calls = _execute(funded_study, use_checked_quote)
    proposals = [row for row in outcome["stage_records"] if row["stage"] == "proposal"]
    assert len(proposals) == 3 and all(row["output"] for row in proposals)
    claims = [item for row in proposals for item in row["output"]["claims"]]
    if len(claims) == 3 and {item["evidence_status"] for item in claims} == {"not_checked"}:
        assert all("verification_status" not in row["packet"]["evidence"][0]
                   for row in calls if row["packet"]["stage"] == "proposal")
        raise AuditBehaviorFailure("experiments-debate-runner-9", "Frozen human-checked passages are passed downstream as unchecked")
    assert all(item["evidence_status"] == "supported" for item in claims)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-10")
def test_experiments_debate_runner_10(funded_study):
    def faulty_review(_provider, packet, base):
        if packet["stage"] == "evidence_review":
            return httpx.Response(503, json={"error": "synthetic unavailability"})
        return _choice(packet, base)

    outcome, calls = _execute(funded_study, faulty_review, workflow="bounded_debate")
    stages = {row["stage"]: row["output"] for row in outcome["stage_records"]}
    assert stages["synthesis"] and stages["audit"]["audit_passed"] is True
    sent_reviews = {row["provider"] for row in calls if row["packet"]["stage"] == "evidence_review"}
    if outcome["status"] == "limited" and stages["evidence_review"] is None and len(sent_reviews) == 1:
        raise AuditBehaviorFailure("experiments-debate-runner-10", "A failed optional evidence pass alone downgrades the otherwise successful study")
    assert outcome["status"] == "completed" or len(sent_reviews) > 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-11")
def test_experiments_debate_runner_11(funded_study):
    _, (_, manifest, _) = funded_study
    snapshots = [snapshot.model_dump(mode="json") for snapshot in manifest.tasks[0].checked_snapshots]
    original = snapshots[0]
    for index in range(24 - len(snapshots)):
        text = (f"Supplier terms {index}: " + "Inspect the size and delivery terms in the quote. " * 50)[:2000]
        snapshots.append({**original, "id": f"passage_test_{index}", "text": text, "sha256": sha256(text.encode()).hexdigest()})
    try:
        outcome, calls = _execute(funded_study, snapshots=snapshots)
    except ValueError as error:
        assert "context" in str(error).lower() or "packet" in str(error).lower()
        return
    observed = {failure["error_code"] for record in outcome["stage_records"] for failure in record["failures"]}
    if outcome["status"] == "failed" and not calls and observed <= {"input_context_unavailable", "packet_context_exhausted", "context_limit"}:
        raise AuditBehaviorFailure("experiments-debate-runner-11", "A frozen case is admitted even though its opening evidence cannot fit a packet")
    assert calls, observed


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-3")
def test_experiments_debate_runner_3(funded_study):
    _, (approval, _, _) = funded_study
    plan = approval.model_dump(mode="json")
    assert int(plan["batch_usd"]) >= 3 and plan["trial_usd"] == "2"
    # Two finish calls and eight individually affordable proposal/review calls
    # can exceed $2 without exceeding the owner's declared batch ceiling.
    try:
        accepted = StudyApproval.model_validate({**plan, "trial_usd": "3"})
    except ValidationError as error:
        if len(error.errors()) == 1 and error.errors()[0]["loc"] == ():
            assert StudyApproval.model_validate(plan).trial_usd == "2"
            raise AuditBehaviorFailure("experiments-debate-runner-3", "The trial approval rejects an affordable higher per-trial ceiling") from error
        raise
    assert accepted.trial_usd == "3"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-5")
def test_experiments_debate_runner_5(funded_study, monkeypatch):
    _, (approval, manifest, configuration) = funded_study
    original = FundedStudyRunner._call

    def execute_with_first(fast):
        observed = Event()
        other = "anthropic" if fast == "openai" else "openai"

        def call(self, trial, step_id, stage, provider, peers, **kwargs):
            value = original(self, trial, step_id, stage, provider, peers, **kwargs)
            if stage == "critique" and provider == fast:
                observed.set()
            return value

        def respond(provider, packet, base):
            stage = packet["stage"]
            value = _choice(packet, base)
            if stage == "proposal" and provider == "openai":
                return {**value, "objections": [{"alias": "new_objection_1", "severity": "material",
                                                "concern": "Installation scope is uncertain."}]}
            if stage == "critique" and provider in {fast, other}:
                if provider == other:
                    assert observed.wait(5), "The first critique was not committed"
                return {**value, "objection_responses": [
                    {"objection_id": issue["id"], "disposition": "withdrawn" if provider == "openai" else "answered",
                     "response": "The base quote describes the installation.", "reference_ids": packet["allowed_reference_ids"][:1]}
                    for issue in packet["open_objections"]
                ]}
            return value

        with monkeypatch.context() as patch:
            patch.setattr(FundedStudyRunner, "_call", call)
            run_approval = approval.model_copy(update={
                "journal_directory": approval.journal_directory.parent / f"synthetic-{fast}",
                "spending_policy_file": approval.spending_policy_file.with_name(f"synthetic-{fast}.json"),
            })
            set_spending_lock(run_approval, False)
            outcome, _ = _execute((None, (run_approval, manifest, configuration)), respond, workflow="bounded_debate")
        issue, = (item for item in outcome["discussion_issues"] if item["concern"] == "Installation scope is uncertain.")
        return issue["status"], tuple(row["stage"] for row in outcome["stage_records"])

    first = execute_with_first("openai")
    second = execute_with_first("anthropic")
    if {first[0], second[0]} == {"withdrawn", "answered_pending_review"} and first[1] != second[1]:
        raise AuditBehaviorFailure("experiments-debate-runner-5", "Reordering identical parallel critiques changes the ledger and later calls")
    assert first == second


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-debate-runner-6")
def test_experiments_debate_runner_6(funded_study, monkeypatch):
    from experiments import study_runner

    lock = Lock()
    now = study_runner.utcnow() + timedelta(seconds=10)

    def clock():
        with lock:
            return now

    def delayed(_provider, packet, base):
        nonlocal now
        stage = packet["stage"]
        with lock:
            now += timedelta(seconds=25 if stage in {"proposal", "critique", "revision"} else 75)
        choice = _choice(packet, base)
        if stage == "critique":
            return {**choice, "objections": [
                {"alias": "new_objection_1", "severity": "material",
                 "concern": "Confirm the quoted dispatch schedule.", "reference_ids": packet["allowed_reference_ids"][:1]},
            ]}
        if packet["role"] == "audit":
            return {**choice, "audit_passed": False, "critical_defects": ["The schedule has not been checked."]}
        return choice

    with monkeypatch.context() as patch:
        patch.setattr(study_runner, "utcnow", clock)
        outcome, calls = _execute(funded_study, delayed, workflow="bounded_debate", clock=clock)
    audited = [call for call in calls if call["packet"]["stage"] == "audit"]
    assert audited and outcome["active_seconds"] >= 300
    roles = {call["packet"]["role"] for call in calls}
    if outcome["status"] == "limited" and "audit" in roles and "synthesis_correction" not in roles:
        raise AuditBehaviorFailure("experiments-debate-runner-6", "Ordinary model latency exhausts the debate arm before a needed correction")
    assert "synthesis_correction" in roles
