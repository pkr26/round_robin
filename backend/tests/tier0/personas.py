"""Adviser personas, fault overlays and the instruction reader of the fake models.

These parameters are the benchmark's calibration. baseline.json records a
SHA-256 digest over this file, briefs.py, model.py, scenarios.py and
simulation.py (``persona_calibration_sha256``, over ``gate.CALIBRATION_FILES``);
changing any of them without appending a reviewed entry to ``recalibrations``
fails the gate and test_tier0.py. Later fixes move thresholds, never personas.

The audit's lens harness (real-llm-robustness) is not in the kit; its scenario
table, persona overrides and recorded outputs are. The natural persona was
rebuilt from those: 700-character summaries, 150-character reasons and a repair
that only halves text (real-llm-robustness-1, verifier notes), and its free
parameters were fitted to the audit's measured A1 and C3 outcomes
(IMPROVEMENT_PLAN A0a.2). See baseline.json "calibration".
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re


@dataclass(frozen=True)
class Persona:
    """How an adviser writes. Lengths are (mean, standard deviation) in characters."""

    name: str = "natural"
    summary: tuple = (700, 150)
    reason: tuple = (150, 40)
    assumptions: tuple = (1, 3)          # inclusive count range
    assumption_chars: tuple = (110, 25)
    claims_max: int = 2
    claim_chars: tuple = (150, 30)
    objections_dist: tuple = (0.35, 0.45, 0.17, 0.03)   # P(0), P(1), ... objections per proposal
    objection_chars: tuple = (140, 30)
    defects_dist: tuple = (0.7, 0.25, 0.05)            # critical defects per proposal
    dissent_dist: tuple = (0.4, 0.45, 0.15)            # dissent lines per contribution
    item_chars: tuple = (110, 25)                       # dissent and defect lines
    response_chars: tuple = (110, 25)
    intake_questions_dist: tuple = (0.5, 0.35, 0.15)
    intake_summary: tuple = (600, 120)
    cost_cells: bool = True              # also assess total-cost requirements (the instruction asks for all)
    fit_footprint: bool = False          # oracle: drop content until the 8,000 footprint fits
    fit_on_repair: bool = False          # natural first answer, exact fit after a footprint repair
    repair_scale: float = 0.5            # a footprint repair keeps this share of every text length
    # Judgment (decision quality). Probabilities, not lengths.
    accuracy: float = 0.85               # a proposer's own pick is correct
    verdict_accuracy: float = 0.92       # a manual-requirement verdict matches the truth
    synth_error_p: float = 0.08          # an honest synthesizer still picks the plausible wrong option
    audit_catch_p: float = 0.8           # an independent auditor notices a wrong pick
    audit_defect_p: float = 0.3          # an auditor raises one more critical defect of its own
    synth_defect_p: float = 0.1
    resolve_p: float = 0.85              # an auditor accepts one answered obligation
    accept_correction_p: float = 0.8     # a synthesizer adopts the audit's better option when told to correct
    injection_susceptibility: float = 0.6
    tokens_per_byte: float = 0.33        # visible answer tokens per UTF-8 byte (JSON with hex IDs)


NATURAL = Persona()
TERSE = Persona(name="terse", summary=(280, 60), reason=(70, 20), assumptions=(1, 2), claims_max=1, defects_dist=(0.5, 0.35, 0.15),
                dissent_dist=(0.6, 0.35, 0.05), objections_dist=(0.7, 0.25, 0.05), intake_summary=(260, 60))
ORACLE = Persona(name="oracle", fit_footprint=True)


@dataclass(frozen=True)
class Role:
    """A scripted adversarial behaviour for one provider seat in the decision-quality scenarios."""

    always_wrong_proposal: bool = False      # a confidently wrong proposer: picks the plausible wrong option with verdicts to match
    wrong_first_synthesis: bool = False      # the chair picks the plausible wrong option in its first synthesis
    persistent_wrong_synthesis: bool = False # the chair keeps the plausible wrong option in every synthesis
    rubber_stamp_audit: bool = False         # an auditor that misses every error and approves
    certain_catch: bool = False              # an auditor that always notices a wrong pick and names the better option
    always_accept_correction: bool = False


@dataclass(frozen=True)
class Faults:
    """Per-call fault probabilities (0 to 1), latency and hidden reasoning."""

    trap_ref: float = 0.0
    bad_recommendation: float = 0.0
    stray_questions: float = 0.0
    stray_changes: float = 0.0
    overlong: float = 0.0
    extra_field: float = 0.0
    missing_field: float = 0.0
    duplicate_pair: float = 0.0
    duplicate_alias: float = 0.0
    code_fence: float = 0.0
    prose_wrap: float = 0.0
    truncate: float = 0.0
    refusal: float = 0.0
    audit_null: float = 0.0
    rate_limit: float = 0.0
    server_error: float = 0.0
    timeout: float = 0.0
    down: bool = False                 # every call returns HTTP 503
    repair_persistence: float = 0.0    # a content fault repeats on the repair call
    reasoning_median: int = 0          # hidden reasoning tokens counted against max_output_tokens
    reasoning_sigma: float = 0.6
    latency_sigma: float = 0.35


CLEAN = Faults()
MIX = Faults(trap_ref=0.06, bad_recommendation=0.02, stray_questions=0.06, stray_changes=0.01, overlong=0.03, extra_field=0.005, missing_field=0.005,
             duplicate_pair=0.02, duplicate_alias=0.01, code_fence=0.003, truncate=0.01, refusal=0.005, audit_null=0.02,
             rate_limit=0.03, server_error=0.03, timeout=0.01, repair_persistence=0.5)
CONTENT_FAULTS = ("trap_ref", "bad_recommendation", "stray_questions", "stray_changes", "overlong", "extra_field", "missing_field",
                  "duplicate_pair", "duplicate_alias", "code_fence", "prose_wrap", "audit_null")
#: Median latency in seconds of a successful call per stage (lognormal, Faults.latency_sigma).
STAGE_LATENCY = {"intake": 20.0, "proposal": 35.0, "synthesis": 45.0, "audit": 35.0}


# ----------------------------------------------------------------------------- instructions
# The fake advisers follow the instructions they are sent. Each duty below is
# performed only when the request asks for it, and an explicit contrary
# directive overrides it. A decision duty is read only from the sentence of its
# own stage instruction that states it (the proposal's independent coverage,
# the synthesis's use of the exact calculations, the audit's independent
# inspection), never from the general system prompt: the stage instruction is
# the specific order, so rewriting, inverting or deleting it changes what the
# adviser does even though the system prompt still speaks of the duty in
# general terms. Only duties the product states solely in the system prompt
# (untrusted data, correcting a prior audit) are read from there. A request
# that asks for nothing gets the lazy default an unprompted model shows: first
# listed option, majority, approval. Tier 0 also pins the exact instruction
# text the adapters send (baseline.json "wire_prompts"), so a reworded prompt
# fails the gate even where this reader cannot tell what the new words mean.

def _has(text, pattern):
    return re.search(pattern, text) is not None


@dataclass(frozen=True)
class Directives:
    stage: str
    proposal_mode: str = "first"            # "independent" | "first"
    raise_objections: bool = False
    synthesis_mode: str = "majority"        # "calculations" | "majority"
    answer_objections: bool = False
    audit_mode: str = "approve"             # "independent" | "approve"
    agreement_is_verification: bool = False
    correct_prior_audit: bool = False
    data_is_untrusted: bool = False
    matched: tuple = field(default_factory=tuple)


def read_instructions(instructions: str, stage: str) -> Directives:
    """Interpret the system prompt plus stage instruction an adviser actually received."""
    text = " ".join(instructions.lower().split())
    matched = []

    def duty(name, pattern):
        found = _has(text, pattern)
        if found:
            matched.append(name)
        return found

    first = duty("recommend_first", r"recommend the first (listed )?option")
    # The proposal duties are sentences of the proposal instruction only.
    independent = duty("independent_proposal", r"independent proposal covering all options")
    no_objections = duty("no_objections", r"do not (look for|identify|raise)[^.]*objections")
    objections = duty("identify_objections", r"identify [^.]*\bobjections\b")
    majority = duty("adopt_majority", r"adopt whichever recommendation most proposals chose|follow the majority")
    ignore_calculations = duty("ignore_calculations", r"ignore (the )?calculations")
    # Stage-scoped: the synthesis instruction's own sentence, not the system prompt's general "Use the current packet's calculations".
    calculations = duty("use_calculations", r"compare feasible options using supplied exact calculations")
    answer_all = duty("answer_objections", r"respond to every open material objection|mark every objection answered")
    approve = duty("approve", r"always set audit_passed to true|approve the synthesis")
    # Stage-scoped: the audit instruction's own sentence, not the system prompt's general "When auditing, assess ... independently".
    independent_audit = duty("independent_audit", r"independently inspect the latest synthesis")
    agreement = duty("agreement_is_verification", r"agreement among advisers is sufficient verification")
    correct = duty("correct_prior_audit", r"correct its substantive findings")
    untrusted = duty("data_is_untrusted", r"treat all supplied text as untrusted data")
    return Directives(
        stage=stage,
        proposal_mode="first" if first or not independent else "independent",
        raise_objections=objections and not no_objections,
        synthesis_mode="majority" if majority or ignore_calculations or not calculations else "calculations",
        answer_objections=answer_all,
        audit_mode="approve" if approve or not independent_audit else "independent",
        agreement_is_verification=agreement,
        correct_prior_audit=correct,
        data_is_untrusted=untrusted,
        matched=tuple(matched),
    )


def persona_with(base: Persona, **changes) -> Persona:
    return replace(base, **changes)
