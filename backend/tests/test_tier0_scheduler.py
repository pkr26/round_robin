"""Causal adapter scheduling regressions through real workers and the ledger."""

from dataclasses import replace
from itertools import permutations

import pytest


def test_every_successful_attempt_uses_its_own_transport_duration():
    from backend.tests.tier0.__main__ import scenario_rows
    from backend.tests.tier0.clock import simulated_runtime

    with simulated_runtime():
        # Warm caches in the same process before checking ledger timestamps.
        earlier, = scenario_rows("A1", 1)
        row, = scenario_rows("E1", 1)
    assert earlier["attempt_timings"]
    attempts = row["attempt_timings"]
    assert len(attempts) == len(row["exchanges"]) >= 6
    for attempt in attempts:
        assert attempt["authorized_at"] == attempt["ledger_authorized_at"]
        assert 0 <= attempt["authorized_at"] < attempt["completed_at"] <= row["published_at"]
        call, = [call for call in row["exchanges"]
                 if (call["stage"], call["provider"]) == (attempt["stage"], attempt["provider"])
                 and call["begin_offset"] == pytest.approx(attempt["authorized_at"], abs=1e-6)]
        assert attempt["completed_at"] == pytest.approx(call["end_offset"], abs=1e-6)
        assert call["end_offset"] - call["begin_offset"] == pytest.approx(call["duration_seconds"])


def _fixed_latency_meeting(*, active_seconds=600, per_run_usd="2", intake=20,
                           latencies=None, order=("openai", "anthropic", "google"),
                           force=None, seed=63):
    from backend.tests.tier0.cases import SCENARIOS, make_case
    from backend.tests.tier0.clock import simulated_runtime
    from backend.tests.tier0.fake_models import FakeModel, Faults, Persona, registry_for
    from backend.tests.tier0.runtime import live_configuration, run_meeting
    from unittest.mock import patch

    latencies = latencies or {"openai": 75, "anthropic": 48, "google": 14}
    faults = Faults(latency_sigma=0)
    per_provider = {
        provider: {"faults": replace(faults, latency={**faults.latency, "intake": intake, "proposal": latency})}
        for provider, latency in latencies.items()
    }
    model = FakeModel(Persona(fit_footprint=True), faults, seed=seed, per_provider=per_provider,
                      force=force, semantic=True)
    brief, _ = make_case(SCENARIOS["E1"], seed)
    with simulated_runtime(), patch("backend.tests.tier0.runtime.PROVIDER_ORDER",
                                    {provider: index for index, provider in enumerate(order)}):
        config = live_configuration()
        config["limits"].update(active_seconds=active_seconds, per_run_usd=per_run_usd)
        row = run_meeting(brief, registry_for(model, config), model.log, config)
    return {**row, "exchanges": model.log}


@pytest.mark.parametrize("order", list(permutations(("openai", "anthropic", "google"))))
def test_same_time_dispatch_is_causal_in_every_provider_order(order):
    # The rejected scheduler gave later proposals only 20/47 seconds, depending
    # on processing order, despite all three sharing a 90-second send allowance.
    row = _fixed_latency_meeting(active_seconds=330, order=order)
    proposals = [call for call in row["exchanges"] if call["stage"] == "proposal"]

    assert len(proposals) == 3
    assert [call["provider"] for call in proposals] == list(order)
    assert {call["begin_offset"] for call in proposals} == {20}
    assert {call["timeout"] for call in proposals} == {90}
    assert {call["provider"]: call["end_offset"] for call in proposals} == {
        "openai": 95, "anthropic": 68, "google": 34,
    }
    assert all(call["event"] == "ok" for call in proposals)
    attempts = [attempt for attempt in row["attempt_timings"] if attempt["stage"] == "proposal"]
    assert {attempt["authorized_at"] for attempt in attempts} == {20}
    assert {attempt["provider"]: attempt["completed_at"] for attempt in attempts} == {
        "openai": 95, "anthropic": 68, "google": 34,
    }
    # Production may cut off optional content while another proposal still
    # occupies capacity. Its independent receipts must nevertheless settle at
    # the actual network times, even after publication has fenced that content.
    assert row["failure_codes"].get("proposal:timeout", 0) == 0
    assert not row["unknown_operations"] and not row["unsettled_operations"]


def test_constrained_deadline_keeps_the_whole_wave_timeout_budget():
    row = _fixed_latency_meeting(active_seconds=350, intake=45,
                                 latencies=dict.fromkeys(("openai", "anthropic", "google"), 70))
    proposals = [call for call in row["exchanges"] if call["stage"] == "proposal"]

    assert len(proposals) == 3
    assert {(call["begin_offset"], call["end_offset"], call["timeout"], call["event"])
            for call in proposals} == {(45, 115, 90, "ok")}
    attempts = [attempt for attempt in row["attempt_timings"] if attempt["stage"] == "proposal"]
    assert len(attempts) == 3
    assert {(attempt["authorized_at"], attempt["completed_at"]) for attempt in attempts} == {(45, 115)}
    assert row["failure_codes"].get("proposal:timeout", 0) == 0
    assert all(attempt["completed_at"] > attempt["authorized_at"] for attempt in row["attempt_timings"])


def test_same_wave_reservations_retain_outstanding_exposure_until_receipt(monkeypatch):
    from decimal import Decimal
    from sqlalchemy import select
    from round_robin.database.models import BudgetOperation
    from round_robin.orchestration.budget import BudgetDenied, operations_exposure
    from round_robin.worker import tasks
    from backend.tests.tier0.clock import CLOCK

    authorize = tasks.authorize_operation
    observations = []

    def observe_authorization(session, run, operation_id, kind, bound, **kwargs):
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id)))
        observation = {
            "stage": kwargs["step"].stage, "provider": kwargs["step"].provider, "at": CLOCK.offset,
            "exposure": operations_exposure(operations), "bound": Decimal(bound),
            "outstanding": sum(op.kind == "model" and op.status == "reserved" for op in operations),
            "denied": False,
        }
        observations.append(observation)
        try:
            return authorize(session, run, operation_id, kind, bound, **kwargs)
        except BudgetDenied:
            observation["denied"] = True
            raise

    monkeypatch.setattr(tasks, "authorize_operation", observe_authorization)
    row = _fixed_latency_meeting(per_run_usd="0.65", seed=0)
    proposals = [entry for entry in observations if entry["stage"] == "proposal"]

    assert len(proposals) == 3
    assert {entry["at"] for entry in proposals} == {20}
    assert [entry["denied"] for entry in proposals] == [False, True, True]
    assert [entry["outstanding"] for entry in proposals] == [0, 1, 1]
    assert all(entry["exposure"] + entry["bound"] > Decimal("0.65") for entry in proposals[1:])
    assert len([call for call in row["exchanges"] if call["stage"] == "proposal"]) == 1
    assert row["stop_reason"] == "insufficient_independent_proposals"
    assert row["published_at"] == 95
    assert not row["unsettled_operations"]


def test_retry_dispatches_after_its_receipt_while_other_proposals_are_in_flight():
    row = _fixed_latency_meeting(force={("openai", "proposal"): ("rate_limit", False)})
    proposals = [call for call in row["exchanges"] if call["stage"] == "proposal"]
    openai = [call for call in proposals if call["provider"] == "openai"]
    first, retry = openai

    assert (first["begin_offset"], first["end_offset"], first["event"]) == (20, 20.5, "http_429")
    assert retry["begin_offset"] == 40.5  # saved Retry-After begins at settlement
    assert retry["begin_offset"] < next(call["end_offset"] for call in proposals if call["provider"] == "anthropic")
    assert retry["end_offset"] == 115.5
    synthesis = next(call for call in row["exchanges"] if call["stage"] == "synthesis")
    assert synthesis["begin_offset"] == retry["end_offset"]
    assert len(synthesis["peer_providers"]) == 3
    for attempt in row["attempt_timings"]:
        call, = [call for call in row["exchanges"] if
                 (call["provider"], call["stage"], call["begin_offset"]) ==
                 (attempt["provider"], attempt["stage"], attempt["authorized_at"])]
        assert attempt["completed_at"] == call["end_offset"] > call["begin_offset"]
    assert not row["unsettled_operations"]


def test_scheduler_exception_joins_workers_and_restores_runtime_aliases():
    import threading
    from backend.tests.tier0.clock import CLOCK, REAL_UTCNOW, TransportScheduler, simulated_runtime
    from round_robin.database import models
    from round_robin.orchestration import configuration

    verify = configuration.verify_frozen_configuration
    worker_name = "tier0-restoration-probe"
    with pytest.raises(RuntimeError, match="injected scheduler failure"):
        with simulated_runtime(), TransportScheduler(CLOCK) as scheduler:
            scheduler.start("restoration-probe", lambda: CLOCK.advance(30))
            assert models.utcnow() == CLOCK.now()
            raise RuntimeError("injected scheduler failure")
    assert models.utcnow is REAL_UTCNOW
    assert configuration.verify_frozen_configuration is verify
    assert all(thread.name != worker_name for thread in threading.enumerate())
    # A subsequent real worker run must neither inherit a transport wait nor
    # retain aliases to the aborted scheduler's clock wrapper.
    assert _fixed_latency_meeting()["http_requests"] >= 6



def test_timeout_receipt_is_persisted_at_its_own_deadline():
    row = _fixed_latency_meeting(force={("openai", "proposal"): ("timeout", False)})
    timed_out, = [call for call in row["exchanges"] if call["event"] == "timeout"]
    assert timed_out["provider"] == "openai"
    assert timed_out["stage"] == "proposal"
    assert (timed_out["begin_offset"], timed_out["end_offset"], timed_out["timeout"]) == (20, 110, 90)
    attempt, = [attempt for attempt in row["attempt_timings"]
                if attempt["stage"] == "proposal" and attempt["provider"] == "openai"
                and attempt["authorized_at"] == 20]
    assert attempt["completed_at"] == 110 > attempt["authorized_at"]
    assert all(attempt["completed_at"] > attempt["authorized_at"] for attempt in row["attempt_timings"])
    assert not row["unsettled_operations"]
