from types import SimpleNamespace

from hypothesis import example, given, strategies as st

from round_robin.orchestration import policies
from round_robin.orchestration.budget import BudgetDenied
from round_robin.providers.base import ProviderFailure
from round_robin.providers.inference import INFERENCE_POLICY


@given(
    stage=st.sampled_from(("synthesis", "audit", "intake")),
    order=st.permutations(("openai", "anthropic", "google")),
    profiled=st.booleans(),
    anthropic_profile=st.booleans(),
    google_profile=st.booleans(),
    capacity_delay=st.integers(min_value=0, max_value=60),
    request_window_ms=st.integers(min_value=89_999, max_value=150_001),
)
@example("synthesis", ("openai", "anthropic", "google"), True, True, False, 0, 120_000)
@example("audit", ("anthropic", "google", "openai"), True, False, True, 10, 120_000)
@example("synthesis", ("anthropic", "google", "openai"), False, True, False, 10, 90_000)
@example("synthesis", ("anthropic", "google", "openai"), False, True, False, 10, 90_001)
def test_recovery_selects_first_eligible_fallback_that_fits(
    stage, order, profiled, anthropic_profile, google_profile, capacity_delay, request_window_ms,
):
    configuration = {
        "mode": "live",
        "funded": True,
        "inference_policy": INFERENCE_POLICY if profiled else None,
        "models": {
            "openai": "gpt-5-mini",
            "anthropic": "claude-opus-4-6" if anthropic_profile else "claude-haiku-4-5",
            "google": "gemini-4-carbon" if google_profile else "gemini-2.0-flash",
        },
        "limits": {"active_seconds": 600},
        "fallbacks": {stage: list(order)},
    }
    audit_tail = 155 if profiled else 95
    protected = {"synthesis": audit_tail, "audit": 0, "intake": 2 * audit_tail}[stage]
    remaining = protected + 25 + capacity_delay + request_window_ms / 1_000
    run = SimpleNamespace(configuration=configuration, active_seconds=600 - remaining, active_started_at=None)
    step = SimpleNamespace(stage=stage, provider="openai", calls=1, infrastructure_claims=1)
    supported = {"anthropic": anthropic_profile, "google": google_profile}
    eligible = {"google"} if stage == "audit" else supported.keys()
    expected = next((provider for provider in order if provider in eligible and request_window_ms > (
        150_000 if profiled and stage != "intake" and supported[provider] else 90_000
    )), None)

    result = policies.plan_recovery(
        run, step, ProviderFailure("authentication"), synthesizer="anthropic",
        capacity_delay_seconds=capacity_delay,
    )

    assert result.retry is (expected is not None)
    assert result.fallback_provider == expected
    assert result.delay_seconds == 0
    assert result.clock_regressed is False


def test_clock_regression_stops_fallback_search(monkeypatch):
    observed = []

    def remaining_active(run):
        observed.append(run)
        if len(observed) == 1:
            raise BudgetDenied("clock_regression")
        return 600

    monkeypatch.setattr(policies, "remaining_active", remaining_active)
    run = SimpleNamespace(configuration={"fallbacks": {"synthesis": ["anthropic", "google"]}})
    step = SimpleNamespace(stage="synthesis", provider="openai", calls=1, infrastructure_claims=1)

    result = policies.plan_recovery(run, step, ProviderFailure("authentication"))

    assert result.clock_regressed is True
    assert result.retry is False
    assert result.fallback_provider is None
    assert observed == [run]
