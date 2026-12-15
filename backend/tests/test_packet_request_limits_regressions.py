"""Packet limits preserve per-stage tokens and explicit pre-send failure."""
import pytest
from round_robin.providers.base import MAX_OUTPUT_TOKENS_CEILING, OUTPUT_TOKENS, STAGE_REQUESTS, ProviderFailure, ProviderRequest


def make_request(stage, tokens=1, timeout=1, effort=None):
    return ProviderRequest(run_id='run_a', step_id='step_a', stage=stage, role_slot=stage,
        brief={}, evidence=[], peer_outputs=[], allowed_reference_ids=frozenset(),
        max_output_tokens=tokens, timeout_seconds=timeout, reasoning_effort=effort)


def assert_invalid(request):
    with pytest.raises(ProviderFailure) as caught:
        request.packet()
    assert caught.value.code == 'invalid_request_limits'
    assert caught.value.retryable is False
    assert caught.value.may_have_sent is False


@pytest.mark.parametrize('stage', list(OUTPUT_TOKENS))
def test_each_stage_accepts_its_token_bounds(stage):
    # A stage's default cap, and a cap the truncation ladder raised up to the ceiling, are both valid; nothing above is.
    assert make_request(stage, 1).packet()['stage'] == stage
    assert make_request(stage, OUTPUT_TOKENS[stage]).packet()['stage'] == stage
    assert make_request(stage, MAX_OUTPUT_TOKENS_CEILING).packet()['stage'] == stage
    assert_invalid(make_request(stage, 0))
    assert_invalid(make_request(stage, MAX_OUTPUT_TOKENS_CEILING + 1))
    assert_invalid(make_request(stage, float(OUTPUT_TOKENS[stage])))


@pytest.mark.parametrize('stage', list(STAGE_REQUESTS))
def test_timeout_boundary_and_fractional_time(stage):
    ceiling = STAGE_REQUESTS[stage].timeout_seconds
    for value in (.1, 1, 90, ceiling):
        assert make_request(stage, timeout=value).packet()['stage'] == stage
    for value in (0, -.1, ceiling + .01, ceiling + 1, float('nan')):
        assert_invalid(make_request(stage, timeout=value))


def test_only_a_known_effort_is_a_valid_request_setting():
    for effort in (None, 'low', 'medium', 'high'):
        assert make_request('synthesis', effort=effort).packet()['stage'] == 'synthesis'
    for effort in ('none', 'minimal', 'xhigh', 'max', 'MEDIUM', ''):
        assert_invalid(make_request('synthesis', effort=effort))
    # The effort is a request setting, like the cap: it is never part of the packet the model reads.
    assert 'reasoning_effort' not in make_request('synthesis', effort='low').packet()


def test_unknown_stage_uses_4096_token_default():
    # Direct helper fallback: ordinary worker stages use explicit OUTPUT_TOKENS keys, and an unknown stage keeps the
    # former 4,096-token and 90-second bounds.
    assert make_request('unlisted', tokens=4096).packet()['stage'] == 'unlisted'
    assert_invalid(make_request('unlisted', tokens=4097))
    assert make_request('unlisted', timeout=90).packet()['stage'] == 'unlisted'
    assert_invalid(make_request('unlisted', timeout=90.01))
