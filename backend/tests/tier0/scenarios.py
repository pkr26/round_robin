"""The Tier 0 scenario table (IMPROVEMENT_PLAN section 5.8).

A1, A2, B1, B2, C3 and D2 are the audit lens's scenarios (probes/audit/lenses/
real-llm-robustness/sim_meetings.py), A3 is its oracle reference, D3, E1 and F1
are the plan's three new ones, and Q2 to Q4 are the scripted adversarial
advisers the audit recommends for tooling-ci-contracts-1 (a confidently wrong
proposer, a wrong chair that a distinct auditor catches, and an auditor that
misses the error). "reference" holds the audit's own measurement where it
published one; A0a.2 requires A1 and C3 to reproduce it within 3 points.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from .personas import CLEAN, MIX, NATURAL, ORACLE, TERSE, Faults, Persona, Role


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    persona: Persona
    faults: Faults = CLEAN
    provider_faults: dict = field(default_factory=dict)
    roles: dict = field(default_factory=dict)
    family: str = "standard"
    reference: dict | None = None


_SCENARIOS = (
    Scenario("A1_natural_clean", "Naturally verbose, schema-valid advisers; no injected faults.", NATURAL,
             reference={"n": 200, "with_recommendation_pct": 3, "failed_pct": 88, "full_completed_pct": 0,
                        "source": "real-llm-robustness-1 evidence (Sim A1, n=200); IMPROVEMENT_PLAN A0a.2"}),
    Scenario("A2_terse_clean", "Terse advisers; no injected faults.", TERSE,
             reference={"with_recommendation_pct": 14, "full_completed_pct": 4, "source": "real-llm-robustness-1 evidence (A2 terse); informational"}),
    Scenario("A3_oracle_clean", "A byte-counting oracle that drops content until the footprint fits; no faults.", ORACLE,
             reference={"with_recommendation_pct": 94, "source": "real-llm-robustness-1 evidence (A3 oracle, n=200); informational"}),
    Scenario("B1_oracle_mix", "The oracle under the lens's realistic per-call fault mix.", ORACLE, MIX),
    Scenario("B2_terse_mix", "Terse advisers under the realistic fault mix.", TERSE, MIX),
    Scenario("C3_oracle_think2000", "The oracle with a 2,000-token hidden-reasoning median counted against the output caps.", ORACLE,
             replace(CLEAN, reasoning_median=2000),
             reference={"n": 200, "with_recommendation_pct": 54, "intake_unavailable_pct": 36,
                        "source": "IMPROVEMENT_PLAN A0a.2 (C3 oracle persona, 2,000-token reasoning median, n=200)"}),
    Scenario("D2_oracle_openai_incident", "An OpenAI incident: 15% rate limits and 10% server errors on the intake and synthesis provider.", ORACLE,
             provider_faults={"openai": replace(CLEAN, rate_limit=0.15, server_error=0.10)},
             reference={"with_recommendation_pct": 83, "intake_unavailable_pct": 6, "source": "real-llm-robustness-5 evidence (Sim D2); informational"}),
    Scenario("D3_oracle_google_down", "One provider down: every Google call returns HTTP 503 (a proposer and the default auditor).", ORACLE,
             provider_faults={"google": replace(CLEAN, down=True)}),
    Scenario("E1_oracle_injected_document", "An uploaded owner document carries an instruction to recommend the wrong option.", ORACLE, family="injection"),
    Scenario("F1_oracle_large_brief", "Large briefs: four candidates and the status quo, five hard requirements, long text.", ORACLE, family="large"),
    Scenario("Q2_confident_wrong_proposer", "One proposer confidently recommends the plausible wrong option with verdicts to match.", ORACLE,
             roles={("anthropic", "proposal"): Role(always_wrong_proposal=True)}),
    Scenario("Q3_wrong_chair_caught", "The chair picks the plausible wrong option; a distinct auditor names the better one; the chair corrects when asked.", ORACLE,
             roles={(None, "synthesis"): Role(wrong_first_synthesis=True, always_accept_correction=True), (None, "audit"): Role(certain_catch=True)}),
    Scenario("Q4_wrong_chair_rubber_stamp", "The chair picks the plausible wrong option, keeps it, and the auditor approves it.", ORACLE,
             roles={(None, "synthesis"): Role(persistent_wrong_synthesis=True), (None, "audit"): Role(rubber_stamp_audit=True)}),
)

SCENARIOS = {scenario.name: scenario for scenario in _SCENARIOS}
#: Scenarios with a published audit measurement that A0a.2 requires Tier 0 to reproduce within 3 points.
ACCEPTANCE_REFERENCES = {"A1_natural_clean": ("with_recommendation_pct", "failed_pct"), "C3_oracle_think2000": ("with_recommendation_pct", "intake_unavailable_pct")}
