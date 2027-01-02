"""DecisionBench: how often a meeting reaches the right decision, scored against answer keys (IMPROVEMENT_PLAN section 5).

Version 0 (work item rd-1-golden-bench, docs/adr/0023-decisions-are-scored-against-answer-keys.md) holds:

- ``golden/cases.py``: the gap round's 40 golden briefs and their hand-set oracles;
- ``reference_calc.py``: an independent reference calculator for the answer keys;
- ``driver.py``: the in-process meeting driver (seed and drain) over the real controller and worker;
- ``golden/legacy_arm.py``: the legacy pipeline run on the golden briefs in the gap round's four variants;
- ``golden/council_arm.py``: Council-Quick meetings on the golden briefs with one wrong seat (rd-8-record-minutes-replays);
- ``score.py``: decision accuracy, repeat-decision agreement and the gap round's judgements, from structured outputs.

Everything here runs offline: scripted and simulated advisers, private SQLite databases and the API in process. No provider
is called.
"""
