"""Research keeps enough active time for the proposals, discussion and finalization."""
from types import SimpleNamespace

import pytest
from round_robin.orchestration.protocol import minimum_viable_seconds
from round_robin.research import service

#: Research also leaves the proposals their minimum viable deadline (worker-dispatch-5): 60 s.
PROPOSALS = minimum_viable_seconds("proposal")


@pytest.mark.parametrize(
    ("configuration", "remaining", "expected"),
    [
        ({}, 260 + PROPOSALS, 45),
        ({"discussion_policy": {"version": "current"}, "finish_policy": {"reserved_active_seconds": 50}}, 260 + PROPOSALS, 45),
        ({"discussion_policy": {"version": "current"}, "finish_policy": {"reserved_active_seconds": 220}}, 260 + PROPOSALS, 15),
        ({"finish_policy": {"reserved_active_seconds": 50}}, 100 + PROPOSALS, 25),
        ({}, 214 + PROPOSALS, 0),
        ({}, 215 + PROPOSALS, 0),
        ({}, 216 + PROPOSALS, 1),
        ({}, 285 + PROPOSALS, 70),
        ({}, 286 + PROPOSALS, 70),
        # Before the proposals' minimum was left, research could run until the tail alone was left (worker-dispatch-5).
        ({}, 216, 0),
        ({}, 260, 0),
    ],
)
def test_research_time_does_not_spend_finish_reserve(monkeypatch, configuration, remaining, expected):
    run = SimpleNamespace(configuration=configuration)
    monkeypatch.setattr(service, "remaining_active", lambda candidate: remaining if candidate is run else 0)
    assert service.research_seconds_available(run) == expected
