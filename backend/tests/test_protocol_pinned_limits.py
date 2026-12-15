"""Every decision for an admitted meeting reads the protocol version it pinned (orchestration-control-8; docs/adr/0013).

The registry tests (backend/tests/test_protocol_registry.py) hold the pure decisions for a version they are given. These
tests hold their callers: each production site that applies a version's finishing time, margin, quorum or correction
allowance is driven through its own code path while a release with a much longer finishing time and margin is current.
Every test is differential. A meeting pinned to bounded-independent-review-v2 gets v2's answer, and the same path gives
a meeting pinned to the release the release's answer, which differs, so no test can pass vacuously. Making any one site
read the current version instead fails at least one behavioural test here (the mutation table in the item's fixer
report), and the source guard fails on any production call of a version-dependent decision that does not name the
run's version.

A meeting whose version the running release does not hold (after a rollback) is never accepted for work it cannot do:
its owner's answer is refused with 409 and the meeting keeps waiting, and no Retry is offered.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import func, select

from backend.tests.protocol_releases import changed_production_release
from backend.tests.register.register_support import (OWNER, PROVIDERS, PatchedSimulated, api_client, drain, factory,  # noqa: F401 - factory is a fixture
                                                     freeze_active_time, make_factory, meeting_brief, seed)
from backend.tests.test_minimum_viable_deadline import failed_final_call, worker_deadline
from backend.tests.test_proposal_cutoff import advance, freeze_remaining, proposals, to_proposals
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import BriefRevision, Command, Run, Step
from round_robin.orchestration import budget, policies, protocol
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, authorize_operation
from round_robin.orchestration.configuration import verify_frozen_configuration
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.research import service as research

V2 = "bounded-independent-review-v2"
UNKNOWN = "bounded-independent-review-v9"
CRITICAL = {"audit_passed": False, "critical_defects": ["The upfront cost misses the delivery charge."]}


def _long_tail(monkeypatch, *, finish=400.0, margin=60):
    """Release, and make current, a version whose finishing time and margin are much longer than v2's (190 s and 25 s),
    with v2's quorum (two proposals) and correction (one), so only the time limits tell the versions apart."""
    return changed_production_release(monkeypatch.setattr, version="bounded-independent-review-v3-long-tail", maximum_corrections=1,
                                      minimum_proposals=2, minimum_finish_seconds=finish, persistence_margin_seconds=margin)


def _stand_in(version):
    """A run that pinned ``version``, as the pure deciders read it."""
    return SimpleNamespace(configuration={"limits": {}, "finish_policy": {"reserved_active_seconds": 190}, "discussion_policy": version.descriptor()})


@contextmanager
def _database(directory):
    """A second database, for a meeting that must be admitted while another one runs (one meeting runs at a time)."""
    made = make_factory(directory)
    try:
        yield made
    finally:
        made.kw["bind"].dispose()


def _admitted(made, suffix):
    run_id = seed(made, suffix=suffix)
    with made.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    return run_id


def _pinned(made, run_id):
    with made() as session:
        return session.get(Run, run_id).configuration["discussion_policy"]["version"]


# --- each site that reads the version's finishing time and margin --------------------------------------------------------

def test_authorization_uses_the_pinned_versions_tail_and_margin(factory, monkeypatch, tmp_path):
    """budget.authorize_operation: the time left before the mandatory tail and its margin."""
    admitted = _admitted(factory, "authorize_v2")
    released = _long_tail(monkeypatch)
    monkeypatch.setattr(budget, "remaining_active", lambda candidate: 300.0)

    def authorize(made, run_id):
        with made.begin() as session:
            run = lock_work_run(session, run_id)
            intake = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
            try:
                authorize_operation(session, run, f"intake_{run_id}", "model", "0", step=intake)
            except BudgetDenied as denial:
                return str(denial)
        return "authorized"

    # v2: 300 - 190 - 25 = 85 s before the tail, above the intake's 30 s minimum.
    assert (_pinned(factory, admitted), authorize(factory, admitted)) == (V2, "authorized")
    with _database(tmp_path / "release") as made:
        started_after = _admitted(made, "authorize_release")
        # Pinned to the release: 300 - 400 - 60 < 0, no time before the tail.
        assert (_pinned(made, started_after), authorize(made, started_after)) == (released.version, "finish_time_reserve")


def test_a_calls_deadline_is_the_pinned_versions(factory, monkeypatch, tmp_path):
    """worker/tasks.build_request: the deadline a call is sent with."""
    admitted = _admitted(factory, "deadline_v2")
    released = _long_tail(monkeypatch)
    with factory() as session:
        run = session.get(Run, admitted)
        # v2: min(240, 300 - 190 - 25) = 85 s.
        assert (run.configuration["discussion_policy"]["version"], worker_deadline(session, run, "proposal", 300.0, monkeypatch)) == (V2, 85.0)
    with _database(tmp_path / "release") as made:
        started_after = _admitted(made, "deadline_release")
        with made() as session:
            run = session.get(Run, started_after)
            # Pinned to the release: 300 - 400 - 60 < 0, so the worker refuses to send the call.
            assert (run.configuration["discussion_policy"]["version"],
                    worker_deadline(session, run, "proposal", 300.0, monkeypatch)) == (released.version, "finish_time_reserve")


def test_research_time_is_the_pinned_versions(monkeypatch):
    """research/service.research_seconds_available: the time research may use before the proposals."""
    monkeypatch.setattr(research, "remaining_active", lambda candidate: 400.0)
    released = _long_tail(monkeypatch, finish=300.0, margin=40)
    # v2: min(70, 400 - 190 - 25 - 60) = 70 s. Pinned to the release: max(0, 400 - 300 - 40 - 60) = 0 s.
    assert research.research_seconds_available(_stand_in(protocol.POLICY_VERSIONS[V2])) == 70
    assert research.research_seconds_available(_stand_in(released)) == 0


def test_a_manual_retry_is_offered_by_the_pinned_versions_rule(factory, monkeypatch):
    """policies.retryable_steps: Retry is offered only when the worker would send the retried call."""
    run_id = failed_final_call(factory, "audit")
    released = _long_tail(monkeypatch)
    monkeypatch.setattr(policies, "remaining_active", lambda candidate: 100.0)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.configuration["discussion_policy"]["version"] == V2
        # v2: the audit would get 100 - 0 - 25 = 75 s, at least its 60 s minimum, so Retry is offered.
        assert [step.stage for step in policies.retryable_steps(session, run)] == ["audit"]
        # The same meeting pinned to the release would get 100 - 0 - 60 = 40 s, so it is not.
        run.configuration = {**run.configuration, "discussion_policy": released.descriptor()}
        assert protocol.verify_policy(run.configuration) and policies.retryable_steps(session, run) == []
        session.rollback()


def test_an_automatic_retry_is_planned_by_the_pinned_versions_rule(monkeypatch):
    """policies.plan_recovery: an automatic retry is planned only when the worker would send it after its wait."""
    step = SimpleNamespace(calls=0, infrastructure_claims=0, stage="proposal", provider="openai")
    monkeypatch.setattr(policies, "remaining_active", lambda candidate: 350.0)
    released = _long_tail(monkeypatch)
    failure = ProviderFailure("timeout", retryable=True, retry_after=0)
    # v2: 350 - 190 - 25 = 135 s, at least the proposal's 60 s, so the retry is planned. Pinned to the release: 350 - 400 - 60.
    assert policies.plan_recovery(_stand_in(protocol.POLICY_VERSIONS[V2]), step, failure).retry is True
    assert policies.plan_recovery(_stand_in(released), step, failure).retry is False


def test_the_proposal_cutoff_is_the_pinned_versions(factory, monkeypatch, tmp_path):
    """controller._cut_unsent_proposals: the finish cutoff that skips unsent proposals."""
    run_id = to_proposals(factory, suffix="cutoff_v2")
    released = _long_tail(monkeypatch)
    freeze_remaining(factory, run_id, 300.0)
    advance(factory, run_id)
    # v2's cutoff is 190 + 25 = 215 s: with 300 s left the three unsent proposals stay pending.
    assert proposals(factory, run_id) == {provider: ("pending", None) for provider in PROVIDERS}
    with _database(tmp_path / "release") as made:
        started_after = to_proposals(made, suffix="cutoff_release")
        assert _pinned(made, started_after) == released.version
        freeze_remaining(made, started_after, 300.0)
        advance(made, started_after)
        # Pinned to the release, the cutoff is 400 + 60 = 460 s: the same three unsent proposals are skipped.
        assert proposals(made, started_after) == {provider: ("skipped", "mandatory_finish_cutoff") for provider in PROVIDERS}


def _first_audit_finds_a_critical_defect():
    failed = set()

    def script(provider, request, n):
        if request.stage != "audit" or request.run_id in failed:
            return None
        failed.add(request.run_id)
        return dict(CRITICAL)
    return script


def test_the_correction_is_reserved_with_the_pinned_versions_tail_and_margin(factory, monkeypatch):
    """controller._reserve_correction: a correction is funded only with time for its synthesis and audit."""
    run_id = _admitted(factory, "correction_v2")
    released = _long_tail(monkeypatch)
    freeze_active_time(factory, run_id, 300.0)
    script = _first_audit_finds_a_critical_defect()
    drain(factory, {provider: PatchedSimulated(provider, script) for provider in PROVIDERS})
    with factory() as session:
        run = session.get(Run, run_id)
        audits = sorted(step.stage_iteration for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")))
        # v2 reserves the correction with 300 s left, above 190 + 25 s: a second synthesis and audit run.
        assert (run.configuration["discussion_policy"]["version"], audits, run.configuration["stage_iteration"]) == (V2, [0, 1], 1), (run.status, run.stop_reason)
    # The release would not: 300 s is under its 400 + 60 s. (A meeting pinned to it cannot even send its intake at 300 s.)
    assert 300.0 <= protocol.mandatory_tail_seconds("proposal", 190, policy=released) + released.persistence_margin_seconds


# --- the end-to-end differential ---------------------------------------------------------------------------------------

def _meeting_across(directory, release=None):
    """A meeting admitted under v2, its active clock frozen at 350 s left once it is admitted, whose google proposal times
    out once (an automatic retry) and whose first audit finds a critical defect (the correction). ``release`` is deployed
    right after admission. Returns what it ended with and every deadline it handed an adviser."""
    with _database(directory) as made:
        run_id = _admitted(made, "across")
        if release is not None:
            release()
        freeze_active_time(made, run_id, 350.0)
        seen, audited = [], _first_audit_finds_a_critical_defect()

        def script(provider, request, n):
            seen.append((request.stage, provider, request.timeout_seconds))
            if request.stage == "proposal" and provider == "google" and n == 1:
                return ProviderFailure("timeout", retryable=True)
            return audited(provider, request, n)

        drain(made, {provider: PatchedSimulated(provider, script) for provider in PROVIDERS})
        with made() as session:
            run = session.get(Run, run_id)
            steps = sorted((step.stage, step.stage_iteration, step.provider, step.status, step.error_code or "", step.calls)
                           for step in session.scalars(select(Step).where(Step.run_id == run_id)))
            return {"status": run.status, "stop_reason": run.stop_reason, "pinned": run.configuration["discussion_policy"]["version"],
                    "steps": steps, "deadlines": sorted(seen)}


def test_an_admitted_meeting_ends_exactly_as_without_a_release_that_lengthens_the_finish(tmp_path, monkeypatch):
    """Every site at once, in one meeting: authorization, each call's deadline, the automatic retry, the cutoff and the
    correction. A release whose finishing time (560 s) and margin (60 s) leave a 350 s meeting no time at all changes
    nothing for a meeting admitted before it."""
    control = _meeting_across(tmp_path / "control")
    assert control["status"] in {"completed", "completed_with_limitations"} and control["pinned"] == V2, control
    assert [step[1] for step in control["steps"] if step[0] == "audit"] == [0, 1], control
    assert any(step[:3] == ("proposal", 0, "google") and step[5] == 2 for step in control["steps"]), control
    released = _meeting_across(tmp_path / "released", release=lambda: _long_tail(monkeypatch, finish=560.0, margin=60))
    assert protocol.CURRENT_POLICY_VERSION == "bounded-independent-review-v3-long-tail"
    assert released == control


# --- a live meeting's operator file is checked against its own version ------------------------------------------------

def test_a_live_runs_unchanged_operator_file_is_checked_against_its_pinned_version(tmp_path, monkeypatch):
    """orchestration/configuration.verify_frozen_configuration re-validates a live meeting's operator file before each
    call. A release that raises the least active time (minimum_active_seconds) must not fail meetings already running on
    an unchanged file; it refuses only a new meeting's preflight with that file."""
    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(synthetic_configuration()))
    settings = replace(Settings(), paid_access_enabled=True, provider_config_file=path)
    run = SimpleNamespace(configuration=run_configuration(settings, "live"), deployment_epoch=settings.deployment_epoch)
    assert (run.configuration["discussion_policy"]["version"], run.configuration["limits"]["active_seconds"]) == (V2, 600)
    released = changed_production_release(monkeypatch.setattr)  # 230 s and 40 s
    assert (protocol.minimum_active_seconds(policy=protocol.POLICY_VERSIONS[V2]), protocol.minimum_active_seconds(policy=released)) == (575, 630)
    # The live meeting's own version still holds the unchanged 600 s file: it goes on.
    verify_frozen_configuration(run, operator_settings=settings)
    # A new meeting would pin the release, whose 630 s the same file does not hold: its preflight is refused.
    with pytest.raises(HTTPException) as refused:
        run_configuration(settings, "live")
    assert (refused.value.status_code, refused.value.detail["code"]) == (422, "provider_configuration_invalid")


# --- every production call names the run's version -------------------------------------------------------------------

#: The decisions whose answer depends on a version (orchestration/protocol.py). Each takes it as ``policy=`` and, without
#: one, reads the current version.
VERSION_DEPENDENT = frozenset({"next_stage", "correction_required", "mandatory_tail_seconds", "deadline_budget_seconds", "recovery_fits",
                               "optional_cutoff_reached", "unsent_proposals_cut", "minimum_active_seconds"})
#: The names that give the current version: only protocol.py may use them (a new run's preflight pins it there).
CURRENT_VERSION = frozenset({"current_policy", "CURRENT_POLICY_VERSION"})


def _named(node):
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None


def test_every_production_call_of_a_version_dependent_decision_names_its_version():
    """A structural guard for the callers the behavioural tests above cannot foresee: every call of a version-dependent
    decision in backend/src/round_robin, outside protocol.py, passes ``policy=`` (and not the literal None), and nothing
    there reads the current version. A decision for an admitted meeting then never silently reads a newer release."""
    package = Path(protocol.__file__).resolve().parents[1]
    unnamed, current, checked = [], [], set()
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package).as_posix()
        if relative == "orchestration/protocol.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=relative)
        # A decision imported under another name is still that decision.
        names = set(VERSION_DEPENDENT) | {alias.asname for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                                         for alias in node.names if alias.name in VERSION_DEPENDENT and alias.asname}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _named(node.func) in names:
                checked.add(relative)
                policy = next((keyword.value for keyword in node.keywords if keyword.arg == "policy"), None)
                if policy is None or isinstance(policy, ast.Constant) and policy.value is None:
                    unnamed.append(f"{relative}:{node.lineno} {_named(node.func)}")
            if isinstance(node, (ast.Name, ast.Attribute)) and _named(node) in CURRENT_VERSION:
                current.append(f"{relative}:{node.lineno} {_named(node)}")
            if isinstance(node, ast.ImportFrom) and any(alias.name in CURRENT_VERSION for alias in node.names):
                current.append(f"{relative}:{node.lineno} import")
    assert not unnamed, f"version-dependent decisions called without the run's pinned version: {unnamed}"
    assert not current, f"the current protocol version read outside orchestration/protocol.py: {current}"
    # The guard reads the real callers (it cannot pass by finding nothing).
    assert {"orchestration/budget.py", "orchestration/controller.py", "orchestration/policies.py", "research/service.py",
            "schemas/provider_configuration.py", "worker/tasks.py"} <= checked, checked


# --- a meeting whose version the running release lacks is never accepted for work ------------------------------------

def test_retry_is_not_offered_for_a_run_the_running_release_cannot_execute(factory, monkeypatch, tmp_path):
    """policies.retryable_steps, the one rule for the visible Retry, the Retry command and the finish money kept for it."""
    run_id = failed_final_call(factory, "audit")
    monkeypatch.setattr(policies, "remaining_active", lambda candidate: 400.0)
    with factory() as session:
        pinned = session.get(Run, run_id).configuration["discussion_policy"]
    with api_client(factory, tmp_path) as client:
        assert client.get(f"/api/runs/{run_id}/snapshot").json()["retryable_stages"] == ["audit"]
        # After a rollback to a release without the meeting's version, or with its descriptor altered, the worker would
        # refuse the retried call (discussion_policy_incompatible): no Retry is offered, and the command is refused.
        for label, change in (("unknown version", {"version": UNKNOWN}), ("altered digest", {"sha256": "0" * 64})):
            with factory.begin() as session:
                run = lock_work_run(session, run_id)
                run.configuration = {**run.configuration, "discussion_policy": {**pinned, **change}}
                version = run.version
            with factory() as session:
                assert policies.retryable_steps(session, session.get(Run, run_id)) == [], label
            view = client.get(f"/api/runs/{run_id}/snapshot").json()
            assert (view["retry_eligible"], view["retryable_stages"]) == (False, []), label
            refused = client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": "audit"})
            assert (refused.status_code, refused.json()["error"]["code"]) == (409, "retry_ineligible"), label
        # A release that holds the version again offers Retry again.
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            run.configuration = {**run.configuration, "discussion_policy": pinned}
        assert client.get(f"/api/runs/{run_id}/snapshot").json()["retryable_stages"] == ["audit"]


def test_an_answer_the_running_release_cannot_honour_is_refused_and_the_meeting_keeps_waiting(factory, tmp_path):
    """POST /clarifications, after a rollback to a release without the meeting's version: before the fix the answer was
    accepted (HTTP 200) and the meeting then failed with discussion_policy_incompatible without a call. Now it is refused
    with 409, nothing is written, and the meeting keeps waiting, so the same answer is accepted after a roll-forward."""
    awaiting = seed(factory, brief=meeting_brief().model_copy(update={"horizon_months": None}), suffix="clarify_unknown")
    drain(factory)
    with factory.begin() as session:
        run = lock_work_run(session, awaiting)
        assert run.status == "awaiting_input"
        pinned = run.configuration["discussion_policy"]
        run.configuration = {**run.configuration, "discussion_policy": {**pinned, "version": UNKNOWN}}
        version = run.version
    with factory() as session:
        revisions = session.scalar(select(func.count()).select_from(BriefRevision).where(BriefRevision.run_id == awaiting))
    command_id = str(uuid4())
    answer = {"command_id": command_id, "expected_run_version": version, "brief": meeting_brief().model_dump(mode="json")}
    with api_client(factory, tmp_path) as client:
        refused = client.post(f"/api/runs/{awaiting}/clarifications", json=answer)
        assert refused.status_code == 409, refused.text
        assert {key: refused.json()["error"][key] for key in ("code", "retry_scope", "command_outcome")} == {
            "code": "discussion_policy_incompatible", "retry_scope": "original_command", "command_outcome": "not_committed"}
        with factory() as session:
            run = session.get(Run, awaiting)
            assert (run.status, run.version, run.configuration["discussion_policy"]["version"]) == ("awaiting_input", version, UNKNOWN)
            assert session.scalar(select(func.count()).select_from(BriefRevision).where(BriefRevision.run_id == awaiting)) == revisions
            assert session.get(Command, (OWNER, command_id)) is None
        # A roll-forward to a release that holds the meeting's version: the same answer is accepted and the meeting ends.
        with factory.begin() as session:
            run = lock_work_run(session, awaiting)
            run.configuration = {**run.configuration, "discussion_policy": pinned}
        accepted = client.post(f"/api/runs/{awaiting}/clarifications", json=answer)
        assert accepted.status_code == 200, accepted.text
        drain(factory)
    with factory() as session:
        run = session.get(Run, awaiting)
        assert (run.status, run.stop_reason, run.configuration["discussion_policy"]["version"]) == ("completed", "protocol_complete", V2)
