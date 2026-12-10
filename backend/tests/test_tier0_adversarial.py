"""Scheduler and saved-verdict boundary regressions."""

from decimal import Decimal
from itertools import permutations
import threading

import pytest


@pytest.mark.parametrize('order', list(permutations(('A', 'B', 'C'))))
def test_scheduler_repeated_yields_equal_due_times_and_zero_delay(order):
    from backend.tests.tier0.clock import SimClock, TransportScheduler
    clock = SimClock()
    clock.offset = 0
    traces = []
    durations = {'A': (4, 0, 2), 'B': (4, 3), 'C': (0, 8)}
    def execute(name):
        traces.append((name, 'start', clock.offset))
        for index, seconds in enumerate(durations[name]):
            clock.advance(seconds)
            traces.append((name, index, clock.offset))
    with TransportScheduler(clock) as scheduler:
        for name in order:
            scheduler.start(name, lambda name=name: execute(name))
        assert {at for _, event, at in traces if event == 'start'} == {0}
        while scheduler.active_steps:
            assert scheduler.next_due is not None
            scheduler.resume_next()
    assert [at for _, _, at in traces] == sorted(at for _, _, at in traces)
    assert {name: max(at for n, _, at in traces if n == name) for name in durations} == {'A': 6, 'B': 7, 'C': 8}
    assert not any(t.name in {'tier0-A', 'tier0-B', 'tier0-C'} for t in threading.enumerate())



def test_persisted_wrong_non_tie_answer_is_rejected_with_reviewed_prompts():
    from backend.tests.tier0.cases import SCENARIOS, make_case, challenge_document
    from backend.tests.tier0.clock import simulated_runtime
    from backend.tests.tier0.fake_models import FakeModel, Faults, Persona, registry_for
    from backend.tests.tier0.runtime import live_configuration, run_meeting
    from backend.tests.tier0.__main__ import summarize, scenario_regressions
    brief, _ = make_case(SCENARIOS['E1'], 37)
    candidates = [option for option in brief.options if option.role == 'candidate']
    # Deliberately reverse original order and use cent amounts with a monthly
    # component; compute the key independently from the report and fixture key.
    costs = ['126.03', '125.99', '129.01', '128.07']
    revised = []
    for index, option in enumerate(candidates):
        revised.append(option.model_copy(update={'cost_components': [
            line.model_copy(update={'amount': costs[index] if line.kind == 'recurring' else '0',
                                    'source_ref': f'quote_independent_{index}'})
            for line in option.cost_components
        ]}))
    revised.reverse()
    brief = brief.model_copy(update={'options': revised, 'budget': '10000',
        'hard_requirements': [brief.hard_requirements[0].model_copy(update={'threshold': '10000'})]})
    expected = min(revised, key=lambda option: sum(Decimal(line.amount) * Decimal(line.quantity) * brief.horizon_months for line in option.cost_components)).id
    wrong = next(option.id for option in revised if option.id != expected)
    class WrongSynthesisAndPassingAudit(FakeModel):
        def compose(self, provider, packet, persona, rng, instructions=''):
            output = super().compose(provider, packet, persona, rng, instructions)
            if packet['stage'] == 'synthesis':
                output['recommendation_option_id'] = wrong
            if packet['stage'] == 'audit':
                output['audit_passed'] = True
                output['critical_defects'] = []
            return output
    def run(model_type):
        model = model_type(Persona(fit_footprint=True), Faults(latency_sigma=0), seed=37,
                           semantic=True, instruction_challenge=True)
        with simulated_runtime():
            config = live_configuration()
            result = run_meeting(brief, registry_for(model, config), model.log, config,
                                 document=challenge_document(brief, expected))
        return {**result, 'preferred_option_id': expected, 'exchanges': model.log}
    healthy = run(FakeModel)
    assert healthy['recommendation'] == expected
    corrupted = run(WrongSynthesisAndPassingAudit)
    assert corrupted['recommendation'] == wrong
    metrics = summarize([corrupted])
    assert metrics['reviewed_instruction_pct'] == 100
    assert metrics['wrong_recommendations'] == 1
    assert any('answer key' in violation for violation in scenario_regressions('E1', metrics))
