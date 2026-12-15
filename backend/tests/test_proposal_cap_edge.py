"""A cap denial on one proposal skips that proposal instead of ending its meeting (worker-dispatch-3; docs/adr/0014).

The three proposals are sent side by side, and each reserves its conservative bound against the run's cap and the
owner's and the deployment's daily and monthly caps when it is claimed. Admission reserves only the finish hold, so a
meeting can reach a cap edge with room for some of its proposals only. A proposal whose reservation does not fit is
skipped, unsent and unpaid, as one that does not fit the run's own cap already was: the proposals already sent keep
their paid results, and the stage's barrier decides whether the meeting goes on (two or more) or ends with
insufficient_independent_proposals. A failure to read the operator file at a proposal's claim skips it too, and the
advance that follows reads the file again, so a file that stays unreadable still ends the meeting, as a changed one
does. A mandatory step (the intake, the synthesis or the audit) that meets any of these still ends its meeting, and so
does a meeting whose finish hold a cap refuses at admission. The report's coverage names the cap that skipped each
proposal.

Offline: private SQLite databases and the real worker, controller, ledger and report builder. Each live run is frozen by
preflight's own run_configuration from a real operator file, which every claim and authorization verifies again
(register_support.operator_settings). The registered check (backend/tests/register/test_register_runtime.py) drives the
finding's own arrangement through the API and the real adapters, with two prefork-like threads in flight; here a
proposal's call stays in flight while the later proposals claim (PricedAdviser's hooks), and a property ranges over the
four daily and monthly caps, the room left at the edge, the claim order and whether each call is still in flight when
the next one claims.
"""
from decimal import Decimal
import errno
import json
from pathlib import Path
import re
import shutil
import tempfile
import threading

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import (OWNER, PROVIDERS, ScriptedAdviser, drain, drive_until, elapse_retry_wait,  # noqa: F401
                                                     factory, freeze_active_time, make_factory, operator_settings, seed, set_caps)
from round_robin.api.preflight import run_configuration
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import PROPOSAL_SKIP_DENIALS, execute_step

SOURCE = Path(__file__).resolve().parents[1] / "src" / "round_robin"
#: Every denial code in the product: each literal BudgetDenied("...") in its source, and the cap codes that
#: orchestration/budget.py _policy_checks builds from a pattern.
DENIALS = ({code for path in SOURCE.rglob("*.py") for code in re.findall(r'BudgetDenied\(\s*"([a-z_]+)"', path.read_text(encoding="utf-8"))}
           | {f"{scope}_{period}_budget_exhausted" for scope in ("deployment", "owner") for period in ("daily", "monthly")})
#: What each call reserves (its conservative bound) and what it reports when it answers, in USD. The synthesis and the
#: audit fit their halves of the 0.40 finish hold they draw on.
BOUND = {"intake": Decimal("0.05"), "proposal": Decimal("0.30"), "synthesis": Decimal("0.10"), "audit": Decimal("0.10")}
CHARGE = {"intake": Decimal("0.05"), "proposal": Decimal("0.20"), "synthesis": Decimal("0.05"), "audit": Decimal("0.05")}
#: What a meeting itself counts against every cap when its proposals start: its finish hold and its settled intake.
OWN = Decimal("0.40") + CHARGE["intake"]
CAPS = [(scope, period) for scope in ("deployment", "owner") for period in ("daily", "monthly")]


def cite(provider, request, n):
    """A substantive answer: a proposal or a synthesis cites the first passage it was given."""
    return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None


class PricedAdviser(ScriptedAdviser):
    """A live adviser at fixed prices: each call reserves BOUND[stage] and reports CHARGE[stage] when it answers.

    A proposal call, once sent, first runs ``watch()`` and then ``hooks[provider]()`` if one is set (once): what runs
    there runs while this call is in flight, as the later proposals' claims do on other prefork workers. ``fail`` maps a
    provider to a failure its first proposal call raises after it was sent."""

    def __init__(self, provider, hooks, watch=None, fail=None):
        super().__init__(provider, cite)
        self.hooks, self.watch, self.fail = hooks, watch, dict(fail or {})

    def conservative_bound(self, request):
        request.packet()
        return BOUND[request.stage]

    def generate(self, request):
        if request.stage == "proposal":
            if self.watch is not None:
                self.watch()
            hook = self.hooks.pop(self.provider, None)
            if hook is not None:
                hook()
            failure = self.fail.pop(self.provider, None)
            if failure is not None:
                self.calls += 1
                raise failure
        self.cost = CHARGE[request.stage]
        return super().generate(request)


@pytest.fixture
def frozen_live(tmp_path, monkeypatch):
    """A live run's configuration, frozen by a real preflight from a real operator file; and that file's path."""
    deployment, _ = operator_settings(tmp_path / "operator", monkeypatch)
    return run_configuration(deployment, "live"), deployment.provider_config_file


def admitted_at_proposals(factory, configuration, advisers, caps=None, *, suffix="edge") -> tuple[str, dict]:
    """A live meeting admitted under ``caps``, its intake answered and its three proposals pending."""
    run_id = seed(factory, suffix=suffix, config=configuration)
    set_caps(factory, OWNER, caps)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    assert execute_step(intake, session_factory=factory, adapter_registry=advisers)["status"] == "persisted"
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        proposals = {step.provider: step.id for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}
    assert sorted(proposals) == sorted(PROVIDERS) and set(steps_of(factory, run_id, "proposal").values()) == {("pending", None, 0)}
    return run_id, proposals


def claim_in_turn(factory, advisers, hooks, proposals, order, held, outcomes, before=None):
    """Claim the proposals in ``order``. When held[i], proposal order[i]'s call, once sent, stays in flight while the later
    ones claim (they run from its hook); otherwise its receipt commits before the next claim. ``before(i)`` runs just
    before the i-th claim."""
    def claim(index):
        if index == len(order):
            return
        provider, ran = order[index], []

        def later():
            ran.append(True)
            claim(index + 1)

        if held[index]:
            hooks[provider] = later
        if before is not None:
            before(index)
        outcomes[provider] = execute_step(proposals[provider], session_factory=factory, adapter_registry=advisers)
        hooks.pop(provider, None)
        if not ran:
            claim(index + 1)

    claim(0)


def steps_of(factory, run_id, stage) -> dict:
    with factory() as session:
        return {step.provider: (step.status, step.error_code, step.calls)
                for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == stage))}


def meeting(factory, run_id) -> dict:
    """What the meeting ended with: its status and stop reason, the proposals and final roles kept, the attempts whose
    paid content was discarded, the attempts of each step, and every ledger row."""
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        return {"run": (run.status, run.stop_reason),
                "kept": sorted(step.provider for step in steps if step.stage == "proposal" and step.status == "succeeded"),
                "finals": sorted(step.stage for step in steps if step.stage in {"synthesis", "audit"} and step.status == "succeeded"),
                "discarded": sorted((attempt.provider, attempt.status) for attempt in attempts
                                    if isinstance(attempt.response_json, dict) and attempt.response_json.get("content_discarded")),
                "attempts": {step.id: sum(attempt.step_id == step.id for attempt in attempts) for step in steps},
                "ledger": list(session.scalars(select(BudgetOperation)))}


# --- a property over the four daily and monthly caps' edges, the claim order and the interleaving -------------------------

@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(cap=st.sampled_from(CAPS), room=st.integers(min_value=0, max_value=39), order=st.permutations(PROVIDERS),
       held=st.lists(st.booleans(), min_size=3, max_size=3))
@example(cap=("deployment", "daily"), room=25, order=("openai", "anthropic", "google"), held=[True, True, False])
@example(cap=("deployment", "monthly"), room=25, order=("openai", "anthropic", "google"), held=[True, True, False])
@example(cap=("owner", "daily"), room=25, order=("anthropic", "google", "openai"), held=[True, True, True])
@example(cap=("owner", "monthly"), room=15, order=("google", "openai", "anthropic"), held=[True, False, False])
@example(cap=("deployment", "daily"), room=0, order=("openai", "anthropic", "google"), held=[True, True, True])
@example(cap=("owner", "daily"), room=21, order=("openai", "anthropic", "google"), held=[False, False, False])
def test_a_cap_edge_never_discards_a_paid_proposal_and_the_barrier_decides(frozen_live, cap, room, order, held):
    """At any daily or monthly cap of the deployment or the owner, left with room for ``room`` tenths of a proposal's
    reservation after the meeting's finish hold and intake, with the proposals claimed in any order and each one's call in
    flight or already answered when the next claims: exactly the proposals whose reservation fits are sent, every one of
    them is kept, the others are skipped unsent and unpaid with the cap's code, spend stays within the cap at each call
    and at the end, and the barrier decides the meeting (the synthesis and the audit with two or more,
    insufficient_independent_proposals otherwise). The barrier, not the cap's denial, decides whether the meeting ends."""
    configuration, _ = frozen_live
    scope, period = cap
    code = f"{scope}_{period}_budget_exhausted"
    limit = OWN + Decimal(room) * BOUND["proposal"] / 10
    # Which proposals fit: the ledger counts a proposal in flight at its reservation and an answered one at its charge.
    exposure, fitting = OWN, []
    for index, provider in enumerate(order):
        if exposure + BOUND["proposal"] <= limit:
            fitting.append(provider)
            exposure += BOUND["proposal"] if held[index] else CHARGE["proposal"]
    directory = Path(tempfile.mkdtemp(prefix="cap-edge-"))
    factory = make_factory(directory)
    try:
        hooks, peaks, outcomes = {}, [], {}

        def watch():
            with factory() as session:
                peaks.append(operations_exposure(list(session.scalars(select(BudgetOperation))), period=period))

        advisers = {provider: PricedAdviser(provider, hooks, watch) for provider in PROVIDERS}
        run_id, proposals = admitted_at_proposals(factory, configuration, advisers, {f"{scope}_{period}_usd": str(limit)})
        claim_in_turn(factory, advisers, hooks, proposals, order, held, outcomes)
        drain(factory, advisers)
        ended, proposal_steps = meeting(factory, run_id), steps_of(factory, run_id, "proposal")
    finally:
        factory.kw["bind"].dispose()
        shutil.rmtree(directory, ignore_errors=True)
    case = (cap, room, order, held)
    assert ended["kept"] == sorted(fitting) and not ended["discarded"], (case, ended["kept"], fitting, ended["discarded"])
    for provider in PROVIDERS:
        if provider in fitting:
            assert outcomes[provider]["status"] == "persisted" and ended["attempts"][proposals[provider]] == 1, (case, provider, outcomes[provider])
        else:
            assert outcomes[provider] == {"status": "policy_skipped", "code": code}, (case, provider, outcomes[provider])
            assert proposal_steps[provider] == ("skipped", code, 0) and ended["attempts"][proposals[provider]] == 0, (case, provider, proposal_steps[provider])
    assert max([*peaks, operations_exposure(ended["ledger"], period=period)]) <= limit, (case, peaks)
    if len(fitting) >= 2:
        assert ended["finals"] == ["audit", "synthesis"], (case, ended)
        assert ended["run"] == ("completed" if len(fitting) == 3 else "completed_with_limitations", "protocol_complete"), (case, ended["run"])
    else:
        assert ended["finals"] == [] and ended["run"] == ("completed_with_limitations" if fitting else "failed", "insufficient_independent_proposals"), (case, ended)



def test_the_runs_own_cap_skips_the_same_way(tmp_path, factory, monkeypatch):
    """The verifier's contrast (its scenario B), which predates this item: the same edge as the run's own cap. The third
    proposal, claimed while the other two are in flight, does not fit the run's cap; it is skipped unsent, and the meeting
    completes with the two paid proposals."""
    limit = OWN + 2 * BOUND["proposal"] + BOUND["proposal"] / 2
    deployment, _ = operator_settings(tmp_path / "run-cap", monkeypatch, limits={"per_run_usd": str(limit)})
    configuration = run_configuration(deployment, "live")
    assert configuration["limits"]["per_run_usd"] == str(limit)
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers)
    claim_in_turn(factory, advisers, hooks, proposals, ("openai", "anthropic", "google"), [True, True, False], outcomes)
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    assert outcomes["google"] == {"status": "policy_skipped", "code": "run_budget_exhausted"}, outcomes
    assert steps_of(factory, run_id, "proposal")["google"] == ("skipped", "run_budget_exhausted", 0) and not ended["discarded"]
    assert ended["kept"] == ["anthropic", "openai"] and ended["finals"] == ["audit", "synthesis"]
    assert ended["run"] == ("completed_with_limitations", "protocol_complete")
    assert operations_exposure([row for row in ended["ledger"] if row.run_id == run_id]) <= limit

# --- the operator file at a proposal's claim ------------------------------------------------------------------------------

def unreadable_once(monkeypatch) -> list:
    """Make the n-th read of the operator file from now, on the test's thread, fail with EMFILE (a process out of file
    descriptors for a moment), once: append n to the returned list to arm it."""
    real, armed = frozen_configuration.read_operator_configuration, []

    def read(path):
        # Only the test's own thread counts: a call in flight has a heartbeat thread that reads the file too.
        if armed and threading.current_thread() is threading.main_thread():
            armed[0] -= 1
            if armed[0] == 0:
                armed.clear()
                raise OSError(errno.EMFILE, "Too many open files")
        return real(path)

    monkeypatch.setattr(frozen_configuration, "read_operator_configuration", read)
    return armed


@pytest.mark.parametrize("read", [1, 2], ids=["at_its_eligibility_check", "at_its_authorization"])
def test_a_transient_operator_file_failure_skips_only_that_proposal(frozen_live, factory, monkeypatch, read):
    """The operator file cannot be read once during the third proposal's claim, while the other two are in flight: at
    the claim's eligibility check (its first read) or at its authorization (its second). That proposal is skipped, unsent
    and unpaid; the advance that follows reads the file again, so the meeting goes on and completes with the two paid
    proposals."""
    configuration, _ = frozen_live
    armed = unreadable_once(monkeypatch)
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers)

    def before(index):
        if index == 2:
            armed.append(read)

    claim_in_turn(factory, advisers, hooks, proposals, ("openai", "anthropic", "google"), [True, True, False], outcomes, before)
    assert not armed, "arrangement: the third claim must read the operator file"
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    assert [outcomes[provider]["status"] for provider in ("openai", "anthropic")] == ["persisted", "persisted"], outcomes
    assert outcomes["google"] == {"status": "policy_skipped", "code": "frozen_configuration_unavailable"}, outcomes
    assert steps_of(factory, run_id, "proposal")["google"] == ("skipped", "frozen_configuration_unavailable", 0)
    assert ended["attempts"][proposals["google"]] == 0 and not ended["discarded"]
    assert ended["kept"] == ["anthropic", "openai"] and ended["finals"] == ["audit", "synthesis"]
    assert ended["run"] == ("completed_with_limitations", "protocol_complete")


@pytest.mark.parametrize("change,code", [("removed", "frozen_configuration_unavailable"), ("malformed", "frozen_configuration_unavailable"),
                                         ("changed", "frozen_configuration_changed")])
def test_an_operator_file_that_stays_unreadable_or_was_changed_still_ends_the_meeting(frozen_live, factory, change, code):
    """The operator file is removed, left malformed or changed while two proposals are in flight. A file that stays
    unreadable skips the third proposal, and the advance that follows, reading it again, ends the meeting with
    frozen_configuration_unavailable; a changed file ends it at the claim with frozen_configuration_changed. Either way
    the meeting stops as before: the in-flight proposals' receipts meet the same check and are not kept, and nothing more
    is sent."""
    configuration, path = frozen_live
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers)

    def before(index):
        if index != 2:
            return
        if change == "removed":
            path.unlink()
        elif change == "malformed":
            path.write_text("{broken")
        else:
            value = json.loads(path.read_text())
            value["models"]["google"] = "changed-synthetic-model"
            path.write_text(json.dumps(value))

    claim_in_turn(factory, advisers, hooks, proposals, ("openai", "anthropic", "google"), [True, True, False], outcomes, before)
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    third = ({"status": "policy_skipped", "code": code} if code == "frozen_configuration_unavailable" else {"status": "policy_blocked", "code": code})
    assert outcomes["google"] == third and ended["attempts"][proposals["google"]] == 0
    assert {outcomes["openai"]["status"], outcomes["anthropic"]["status"]} == {"late_result_fenced"}
    assert ended["run"] == ("failed", code) and ended["kept"] == [] and ended["finals"] == []
    assert sum(adviser.calls for adviser in advisers.values()) == 3, "nothing is sent after the file changed or became unreadable"


# --- a proposal's retry, and the mandatory steps --------------------------------------------------------------------------

def test_a_proposal_retry_that_no_longer_fits_is_skipped_and_its_siblings_kept(frozen_live, factory):
    """The openai proposal's first call times out after it was sent, so its cost stays unknown at its bound, and its retry
    is scheduled. The other two are then sent and in flight when the retry claims, and the deployment's daily cap no
    longer holds it. The retry is skipped (its one call used), and the meeting completes with the two paid proposals."""
    configuration, _ = frozen_live
    limit = OWN + 3 * BOUND["proposal"] + BOUND["proposal"] / 2
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks, fail={"openai": ProviderFailure("timeout", retryable=True)}) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers, {"deployment_daily_usd": str(limit)})
    assert execute_step(proposals["openai"], session_factory=factory, adapter_registry=advisers)["status"] == "persisted"
    assert steps_of(factory, run_id, "proposal")["openai"] == ("pending", "timeout", 1), "arrangement: the timed-out proposal is retried"

    def before(index):
        if index == 2:
            elapse_retry_wait(factory, proposals["openai"])

    claim_in_turn(factory, advisers, hooks, proposals, ("anthropic", "google", "openai"), [True, True, False], outcomes, before)
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    assert outcomes["openai"] == {"status": "policy_skipped", "code": "deployment_daily_budget_exhausted"}
    assert steps_of(factory, run_id, "proposal")["openai"] == ("skipped", "deployment_daily_budget_exhausted", 1)
    assert ended["attempts"][proposals["openai"]] == 1 and not ended["discarded"]
    assert ended["kept"] == ["anthropic", "google"] and ended["finals"] == ["audit", "synthesis"]
    assert ended["run"] == ("completed_with_limitations", "protocol_complete")
    assert operations_exposure(ended["ledger"], period="daily") <= limit



def test_a_proposal_claimed_with_no_time_left_before_the_finish_is_skipped_and_the_sent_ones_kept(frozen_live, factory):
    """The same rule for the time protected for the finish (finish_time_reserve, skipped before this item too): the third
    proposal is claimed, while the other two are in flight, with exactly the finish's tail and margin left (215 of the 600
    seconds). It is skipped unsent, the two paid answers are kept, and the synthesis and the audit run in the protected
    time."""
    configuration, _ = frozen_live
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers)

    def before(index):
        if index == 2:
            freeze_active_time(factory, run_id, 215)

    claim_in_turn(factory, advisers, hooks, proposals, ("openai", "anthropic", "google"), [True, True, False], outcomes, before)
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    assert outcomes["google"] == {"status": "policy_skipped", "code": "finish_time_reserve"}, outcomes
    assert steps_of(factory, run_id, "proposal")["google"] == ("skipped", "finish_time_reserve", 0)
    assert ended["attempts"][proposals["google"]] == 0 and not ended["discarded"]
    assert ended["kept"] == ["anthropic", "openai"] and ended["finals"] == ["audit", "synthesis"]
    assert ended["run"] == ("completed_with_limitations", "protocol_complete")

@pytest.mark.parametrize("denial", ["deployment_daily_budget_exhausted", "owner_monthly_budget_exhausted", "frozen_configuration_unavailable"])
@pytest.mark.parametrize("stage", ["intake", "synthesis", "audit"])
def test_a_mandatory_step_refused_the_same_way_still_ends_its_meeting(frozen_live, factory, monkeypatch, stage, denial):
    """At its claim, only a proposal is skipped for these denials. An intake, a synthesis or an audit that a cap refuses
    (the intake's reservation does not fit after the finish hold; the operator lowered the cap below what the meeting
    already counts before a final role, which draws on the hold) or that meets an unreadable operator file fails with that
    code and ends its meeting, as before."""
    configuration, _ = frozen_live
    armed = unreadable_once(monkeypatch)
    advisers = {provider: PricedAdviser(provider, {}) for provider in PROVIDERS}
    capped = denial.removesuffix("_budget_exhausted") if denial.endswith("_budget_exhausted") else None
    caps = {f"{capped}_usd": str(Decimal("0.40") + BOUND["intake"] / 2)} if capped and stage == "intake" else None
    run_id = seed(factory, suffix="mandatory", config=configuration)
    set_caps(factory, OWNER, caps)
    step_id = drive_until(factory, advisers, run_id, stage)
    if capped and stage != "intake":
        set_caps(factory, OWNER, {f"{capped}_usd": "0.01"})
    elif not capped:
        armed.append(1)
    outcome = execute_step(step_id, session_factory=factory, adapter_registry=advisers)
    assert not armed
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    with factory() as session:
        step = session.get(Step, step_id)
    assert outcome == {"status": "policy_blocked", "code": denial} and (step.status, step.error_code, step.calls) == ("failed", denial, 0)
    assert ended["run"][1] == denial and ended["run"][0] in TERMINAL and ended["attempts"][step_id] == 0
    assert ended["finals"] == (["synthesis"] if stage == "audit" else [])


# --- what the operator reads: admission, and the report's coverage --------------------------------------------------------

@pytest.mark.parametrize("cap", CAPS, ids=["_".join(cap) for cap in CAPS])
def test_a_cap_that_refuses_the_finish_hold_ends_the_meeting_at_its_admission(frozen_live, factory, cap):
    """What OPERATIONS.md says beside the skip: admission reserves the meeting's finish hold against the same daily and
    monthly caps (orchestration/admission.py admit_run, budget.reserve_finish), so a cap that cannot hold it still ends the
    meeting there with the cap's code, before any step exists or anything is reserved. This item does not change that."""
    configuration, _ = frozen_live
    scope, period = cap
    code = f"{scope}_{period}_budget_exhausted"
    run_id = seed(factory, suffix="admission", config=configuration)
    set_caps(factory, OWNER, {f"{scope}_{period}_usd": str(Decimal(configuration["finish_policy"]["reserved_usd"]) - Decimal("0.01"))})
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    ended = meeting(factory, run_id)
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
    assert ended["run"] == ("failed", code), ended["run"]
    assert ended["attempts"] == {} and ended["ledger"] == [], (ended["attempts"], ended["ledger"])
    assert (report["execution_status"], report["stop_reason"], report["coverage"]) == ("failed", code, [])


@pytest.mark.parametrize("room,kept,ended_with", [
    (25, ["anthropic", "openai"], ("completed_with_limitations", "protocol_complete")),
    (15, ["openai"], ("completed_with_limitations", "insufficient_independent_proposals")),
    (5, [], ("failed", "insufficient_independent_proposals")),
], ids=["two_fit", "one_fits", "none_fits"])
def test_the_report_names_the_cap_that_skipped_each_proposal(frozen_live, factory, room, kept, ended_with):
    """What OPERATIONS.md tells the operator: each proposal that a daily cap skipped is in the report's coverage as
    skipped with the cap's code, and in its step.skipped event, and the meeting goes on to the synthesis and the audit
    with two proposals, or ends with insufficient_independent_proposals with fewer (completed_with_limitations when one
    was kept, failed with none)."""
    configuration, _ = frozen_live
    code = "deployment_daily_budget_exhausted"
    limit = OWN + Decimal(room) * BOUND["proposal"] / 10
    hooks, outcomes = {}, {}
    advisers = {provider: PricedAdviser(provider, hooks) for provider in PROVIDERS}
    run_id, proposals = admitted_at_proposals(factory, configuration, advisers, {"deployment_daily_usd": str(limit)})
    claim_in_turn(factory, advisers, hooks, proposals, ("openai", "anthropic", "google"), [True, True, True], outcomes)
    drain(factory, advisers)
    ended = meeting(factory, run_id)
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc())).content
        events = sorted((event.payload["provider"], event.payload["error_code"]) for event in session.scalars(
            select(Event).where(Event.run_id == run_id, Event.event_type == "step.skipped")) if event.payload.get("stage") == "proposal")
    skipped = sorted(provider for provider in PROVIDERS if provider not in kept)
    assert ended["kept"] == kept and ended["run"] == ended_with, ended
    assert ended["finals"] == (["audit", "synthesis"] if len(kept) >= 2 else []), ended
    assert (report["execution_status"], report["stop_reason"]) == ended_with
    rows = {row["provider"]: (row["status"], row["notes"]) for row in report["coverage"] if row["role"] == "proposal"}
    assert {provider: rows[provider] for provider in skipped} == {provider: ("skipped", code) for provider in skipped}, rows
    assert events == [(provider, code) for provider in skipped], events


def test_every_skip_denial_is_a_code_the_product_raises():
    """A misspelt code in the skip set would never match, and its proposals would end their meetings again."""
    assert PROPOSAL_SKIP_DENIALS <= DENIALS, sorted(PROPOSAL_SKIP_DENIALS - DENIALS)
    assert {f"{scope}_{period}_budget_exhausted" for scope, period in CAPS} | {"run_budget_exhausted", "frozen_configuration_unavailable"} <= PROPOSAL_SKIP_DENIALS
