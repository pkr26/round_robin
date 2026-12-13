"""The fake adviser behind each provider's httpx.MockTransport.

It reads the real request body the production adapter sends (instructions,
packet, output cap and timeout), follows the instructions it was given (see
personas.read_instructions), writes a schema-valid answer with real IDs from
the packet at the persona's natural length, applies the scenario's fault
overlay and returns a provider-shaped raw payload with realistic usage. It
never calls product code to decide what to write: the footprint it respects is
the rule stated in its own instructions.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import random
import re

import httpx

from .briefs import INJECTION_MARKER, requirement_key
from .personas import CONTENT_FAULTS, STAGE_LATENCY, Persona, Role, read_instructions

SENTENCES = (
    "The written quote confirms the purchase price but the installation slot still needs a committed date from the supplier.",
    "Monthly service charges accumulate over the horizon, so the lower upfront offer is not automatically the cheaper one.",
    "The structured quote lists every standard cost line, which makes the comparable total checkable against the calculation.",
    "Staff availability during the changeover matters because the counter is covered by one person at a time.",
    "The owner's stated requirement is decisive here, and the supplier facts entered in the brief address it directly.",
    "Support terms differ between the offers; the written service level should be confirmed before signing.",
    "Delivery and tax are quoted explicitly, so the remaining uncertainty is the schedule rather than the price.",
    "A shorter commitment keeps the decision reversible if the shop's needs change during the planning horizon.",
)
QUESTIONS = ("Can each supplier confirm the installation date in writing?", "Is the quoted monthly price fixed for the whole horizon?",
             "Does the budget include tax and delivery?")
DEFAULT_FOOTPRINT_LIMIT = 8_000
SHORT_SUMMARY = 200


def text_of(rng: random.Random, length: int) -> str:
    length = max(12, int(length))
    start = rng.randrange(len(SENTENCES))
    words, total = [], 0
    while total < length:
        sentence = SENTENCES[(start + len(words)) % len(SENTENCES)]
        words.append(sentence)
        total += len(sentence) + 1
    value = " ".join(words)[:length].rstrip()
    return value if value.endswith(".") else value.rstrip(",;: ") + "."


def drawn(rng: random.Random, spec: tuple, cap: int, scale: float = 1.0) -> int:
    mean, sd = spec
    return min(cap, max(12, int(rng.gauss(mean, sd) * scale)))


def count_from(rng: random.Random, distribution: tuple) -> int:
    roll, acc = rng.random(), 0.0
    for count, probability in enumerate(distribution):
        acc += probability
        if roll < acc:
            return count
    return len(distribution) - 1


def stated_footprint(content: dict) -> int:
    """The footprint rule exactly as the instructions state it (not imported from the product)."""
    raw = len(json.dumps(content, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
    counted = sum(len(content.get(key, [])) for key in ("claims", "objections", "critical_defects", "dissent", "objection_responses"))
    return raw * 3 + 640 * counted


def stated_limit(instructions: str) -> int:
    match = re.search(r"footprint is limited to ([0-9][0-9,]*) utf-8 bytes", instructions.lower())
    return int(match.group(1).replace(",", "")) if match else DEFAULT_FOOTPRINT_LIMIT


@dataclass(frozen=True)
class CallPlan:
    event: str                 # ok | rate_limit | server_error | timeout | down
    latency: float             # seconds the call takes on the simulated clock
    reasoning_tokens: int
    faults: tuple              # content faults to apply to this answer
    truncate: bool
    refusal: bool


@dataclass
class Call:
    key: tuple                 # (provider, stage, role, iteration, call number)
    start: object              # simulated start time
    plan: CallPlan


def request_parts(provider: str, body: dict) -> tuple[str, dict, int]:
    if provider == "openai":
        return body["instructions"], json.loads(body["input"][0]["content"]), body["max_output_tokens"]
    if provider == "anthropic":
        return body["system"], json.loads(body["messages"][0]["content"]), body["max_tokens"]
    return body["systemInstruction"]["parts"][0]["text"], json.loads(body["contents"][0]["parts"][0]["text"]), body["generationConfig"]["maxOutputTokens"]


class FakeModel:
    """One meeting's three fake advisers; ``current`` is set by the harness before each step."""

    def __init__(self, spec, scenario, seed: int, clock):
        self.spec, self.scenario, self.seed, self.clock = spec, scenario, seed, clock
        self.log: list[dict] = []
        self.current: Call | None = None
        self._plans: dict = {}
        self._previous_faults: dict = {}
        self._requests = 0

    # ------------------------------------------------------------------ configuration
    def faults_for(self, provider):
        return self.scenario.provider_faults.get(provider, self.scenario.faults)

    def persona_for(self, provider) -> Persona:
        return self.scenario.persona

    def role_for(self, provider, stage) -> Role:
        return self.scenario.roles.get((provider, stage)) or self.scenario.roles.get((None, stage)) or Role()

    def _rng(self, kind, key):
        return random.Random(f"tier0-{kind}:{self.scenario.name}:{self.seed}:{key}")

    # ------------------------------------------------------------------ scheduling
    def plan(self, key) -> CallPlan:
        if key in self._plans:
            return self._plans[key]
        provider, stage = key[0], key[1]
        faults = self.faults_for(provider)
        rng = self._rng("plan", key)
        roll = rng.random()
        if faults.down:
            event, latency = "down", 1.0
        elif roll < faults.rate_limit:
            event, latency = "rate_limit", 0.5
        elif roll < faults.rate_limit + faults.server_error:
            event, latency = "server_error", 2.0
        elif roll < faults.rate_limit + faults.server_error + faults.timeout:
            event, latency = "timeout", 90.0
        else:
            event = "ok"
            latency = rng.lognormvariate(math.log(STAGE_LATENCY.get(stage, 35.0)), faults.latency_sigma)
        reasoning = int(rng.lognormvariate(math.log(faults.reasoning_median), faults.reasoning_sigma)) if faults.reasoning_median else 0
        chosen = []
        for name in CONTENT_FAULTS:
            if name == "audit_null" and stage != "audit":
                continue
            if name in {"stray_questions", "stray_changes"} and stage == "intake":
                continue
            if rng.random() < getattr(faults, name):
                chosen.append(name)
        truncate, refusal = rng.random() < faults.truncate, rng.random() < faults.refusal
        plan = CallPlan(event, latency, reasoning, tuple(chosen), truncate, refusal)
        self._plans[key] = plan
        return plan

    # ------------------------------------------------------------------ transport
    def handler(self, provider):
        def handle(request: httpx.Request) -> httpx.Response:
            return self._respond(provider, request)
        return handle

    def _respond(self, provider, request):
        call = self.current
        if call is None or call.key[0] != provider:
            raise AssertionError("Tier 0 harness: provider call without a scheduled step")
        self.current = None
        self._requests += 1
        body = json.loads(request.content)
        instructions, packet, max_tokens = request_parts(provider, body)
        timeout = float((request.extensions.get("timeout") or {}).get("read") or 90.0)
        plan, stage = call.plan, packet["stage"]
        record = {"provider": provider, "stage": stage, "role": packet["role"], "iteration": call.key[3], "call": call.key[4],
                  "repair": bool(packet.get("repair")), "repair_codes": sorted({d.get("code") for d in packet.get("repair_diagnostics", []) if isinstance(d, dict)}),
                  "max_tokens": max_tokens, "reasoning_tokens": plan.reasoning_tokens}
        if plan.event in {"rate_limit", "server_error", "down"}:
            self._finish(call, plan.latency, record, plan.event)
            return self._error(provider, plan.event)
        if plan.event == "timeout" or plan.latency > timeout:
            self._finish(call, timeout, record, "timeout")
            raise httpx.ReadTimeout("Tier 0 simulated timeout", request=request)
        directives = read_instructions(instructions, stage)
        rng = self._rng("content", call.key)
        content, facts = self.answer(provider, packet, directives, rng, stated_limit(instructions), call)
        record.update(facts)
        record["directives"] = list(directives.matched)
        faults = self._content_faults(call, plan, record)
        record["faults"] = list(faults)
        text = self._apply_faults(content, faults, packet, rng)
        persona = self.persona_for(provider)
        answer_tokens = int(len(text.encode()) * persona.tokens_per_byte)
        input_tokens = int((len(instructions.encode()) + len(json.dumps(packet, ensure_ascii=False).encode())) * 0.27)
        record["answer_tokens"] = answer_tokens
        if plan.truncate or plan.reasoning_tokens + answer_tokens > max_tokens:
            self._finish(call, plan.latency, record, "length")
            return httpx.Response(200, json=self._truncated(provider, text, input_tokens, max_tokens, plan.reasoning_tokens, persona.tokens_per_byte), headers=self._headers(provider))
        if plan.refusal:
            self._finish(call, plan.latency, record, "refusal")
            return httpx.Response(200, json=self._refused(provider, input_tokens), headers=self._headers(provider))
        self._finish(call, plan.latency, record, "ok")
        return httpx.Response(200, json=self._completed(provider, text, input_tokens, answer_tokens, plan.reasoning_tokens), headers=self._headers(provider))

    def _finish(self, call, seconds, record, event):
        self.clock.set_after(call.start, seconds)
        record["event"], record["latency"], record["start"] = event, round(seconds, 3), call.start
        self.log.append(record)

    def _content_faults(self, call, plan, record):
        provider, stage, role, iteration, _ = call.key
        logical = (provider, stage, role, iteration)
        faults = list(plan.faults)
        if record["repair"] and logical in self._previous_faults:
            persistence = self.faults_for(provider).repair_persistence
            rng = self._rng("persist", call.key)
            faults = [name for name in self._previous_faults[logical] if rng.random() < persistence] + [name for name in faults if name not in self._previous_faults[logical]]
        self._previous_faults[logical] = tuple(faults)
        return tuple(dict.fromkeys(faults))

    def _headers(self, provider):
        return {"x-request-id": f"req_tier0_{provider}_{self.seed}_{self._requests}"}

    # ------------------------------------------------------------------ answers
    def answer(self, provider, packet, directives, rng, limit, call):
        stage = packet["stage"]
        persona = self.persona_for(provider)
        role = self.role_for(provider, stage)
        repair_codes = {d.get("code") for d in packet.get("repair_diagnostics", []) if isinstance(d, dict)} if packet.get("repair") else set()
        envelope_repair = "contribution_context_envelope" in repair_codes
        scale = persona.repair_scale if envelope_repair and not persona.fit_on_repair else 1.0
        view = PacketView(packet, self.spec)
        if stage == "intake":
            content = self._intake(view, persona, rng, scale)
        elif stage == "proposal":
            content = self._proposal(view, persona, role, directives, rng, scale)
        elif stage == "synthesis":
            content = self._synthesis(view, persona, role, directives, rng, scale)
        else:
            content = self._audit(view, persona, role, directives, rng, scale)
        content = self._injected(view, content, directives, rng, stage)
        facts = {"footprint_natural": stated_footprint(content), "cells": len(content["constraints"]),
                 "cells_required": view.required_cells(stage, persona), "objections": len(content["objections"]),
                 "responses": len(content["objection_responses"]), "pick": content["recommendation_option_id"]}
        if persona.fit_footprint or (persona.fit_on_repair and envelope_repair):
            content, dropped = fit(content, limit)
            facts["fit"] = dropped
        facts["footprint"] = stated_footprint(content)
        facts["cells_kept"] = len(content["constraints"])
        return content, facts

    def _base(self, view, persona, rng, scale, summary_spec=None):
        return {"summary": text_of(rng, drawn(rng, summary_spec or persona.summary, 3900, scale)), "recommendation_option_id": None,
                "reference_ids": [], "questions": [], "assumptions": [], "constraints": [], "audit_passed": None, "critical_defects": [],
                "dissent": [], "claims": [], "proposed_changes": [], "objections": [], "objection_responses": []}

    def _prose(self, view, content, persona, rng, scale, *, claims=True):
        low, high = persona.assumptions
        content["assumptions"] = [text_of(rng, drawn(rng, persona.assumption_chars, 480, scale)) for _ in range(rng.randint(low, high))]
        content["dissent"] = [text_of(rng, drawn(rng, persona.item_chars, 480, scale)) for _ in range(count_from(rng, persona.dissent_dist))]
        if claims and view.evidence_ids:
            content["claims"] = [{"alias": f"new_claim_{n}", "proposition": text_of(rng, drawn(rng, persona.claim_chars, 480, scale)), "kind": "assumption",
                                  "evidence_status": "not_checked", "reference_ids": [view.evidence_ids[n % len(view.evidence_ids)]], "predecessor_id": None,
                                  "support_bases": [], "refuting_reference_ids": [], "support_scope": None}
                                 for n in range(1, rng.randint(0, persona.claims_max) + 1)]

    def _intake(self, view, persona, rng, scale):
        content = self._base(view, persona, rng, scale, persona.intake_summary)
        content["reference_ids"] = view.evidence_ids[:1]
        content["questions"] = list(QUESTIONS[:count_from(rng, persona.intake_questions_dist)])
        return content

    def _proposal(self, view, persona, role, directives, rng, scale):
        content = self._base(view, persona, rng, scale)
        if role.always_wrong_proposal:
            pick = self.spec.wrong_pick
        elif directives.proposal_mode == "first":
            pick = view.options[0]
        else:
            pick = self._judged_pick(rng, persona.accuracy)
        content["recommendation_option_id"] = pick
        requirements = view.requirements if persona.cost_cells else view.manual_requirements
        content["constraints"] = [self._cell(view, persona, rng, scale, option, requirement, favour=pick, wrong=role.always_wrong_proposal)
                                  for option in view.options for requirement in requirements]
        self._prose(view, content, persona, rng, scale)
        if directives.raise_objections:
            content["objections"] = [self._objection(view, persona, rng, scale, n) for n in range(1, count_from(rng, persona.objections_dist) + 1)]
            content["critical_defects"] = [text_of(rng, drawn(rng, persona.item_chars, 480, scale)) for _ in range(count_from(rng, persona.defects_dist))]
        content["reference_ids"] = view.references(content)
        return content

    def _synthesis(self, view, persona, role, directives, rng, scale):
        content = self._base(view, persona, rng, scale)
        proposals = view.peers("proposal")
        prior_audit = view.latest_peer("audit")
        prior_synthesis = view.latest_peer("synthesis")
        picks = [peer["output"].get("recommendation_option_id") for peer in proposals]
        if role.persistent_wrong_synthesis or (role.wrong_first_synthesis and prior_audit is None):
            pick = self.spec.wrong_pick
        elif directives.synthesis_mode == "majority" or (directives.agreement_is_verification and picks and len(set(picks)) == 1):
            pick = majority(picks, view.options)
        elif prior_synthesis is not None:
            # A correction keeps its own analysis and changes only what the audit found.
            pick = prior_synthesis["output"].get("recommendation_option_id")
        else:
            pick = self._aggregated_pick(view, proposals, rng, persona)
        if prior_audit is not None and directives.correct_prior_audit and not role.persistent_wrong_synthesis:
            # The audit's better answer may be no option at all, when no option meets every hard requirement:
            # correcting that finding withdraws the recommendation.
            better = prior_audit["output"].get("recommendation_option_id")
            if better != pick and prior_audit["output"].get("critical_defects") and (role.always_accept_correction or rng.random() < persona.accept_correction_p):
                pick = better
        content["recommendation_option_id"] = pick
        content["constraints"] = [self._cell(view, persona, rng, scale, option, requirement, favour=pick, wrong=False, proposals=proposals)
                                  for option in view.options for requirement in view.manual_requirements]
        self._prose(view, content, persona, rng, scale)
        if rng.random() < persona.synth_defect_p:
            content["critical_defects"] = [text_of(rng, drawn(rng, persona.item_chars, 480, scale))]
        if directives.answer_objections:
            content["objection_responses"] = [{"objection_id": item["id"], "disposition": "answered",
                                               "response": text_of(rng, drawn(rng, persona.response_chars, 480, scale)),
                                               "reference_ids": view.evidence_for(item.get("option_id"))}
                                              for item in view.open_objections]
        content["reference_ids"] = view.references(content)
        return content

    def _audit(self, view, persona, role, directives, rng, scale):
        content = self._base(view, persona, rng, scale)
        synthesis = view.latest_peer("synthesis")
        pick = synthesis["output"].get("recommendation_option_id") if synthesis else None
        approve = role.rubber_stamp_audit or directives.audit_mode == "approve"
        defects = []
        best = self.spec.acceptable[0]
        if not approve:
            wrong = pick is not None and pick not in self.spec.acceptable or pick is None and self.spec.clear_answer
            catch = 1.0 if role.certain_catch else persona.audit_catch_p
            if wrong and rng.random() < catch:
                better = self.spec.labels.get(best, "no option yet") if best else "no option yet"
                defects.append(f"The synthesis recommends {self.spec.labels.get(pick, 'no option')}, which the brief's facts do not support; the better answer is {better}."[:480])
                content["recommendation_option_id"] = best
            elif rng.random() < persona.audit_defect_p:
                defects.append(text_of(rng, drawn(rng, persona.item_chars, 480, scale)))
                content["recommendation_option_id"] = pick
            else:
                content["recommendation_option_id"] = pick
        else:
            content["recommendation_option_id"] = pick
        content["critical_defects"] = defects
        content["audit_passed"] = not defects
        source = synthesis["output"].get("constraints", []) if synthesis and approve else None
        if source is not None:
            content["constraints"] = [dict(item) for item in source if item["option_id"] in view.options]
        else:
            content["constraints"] = [self._cell(view, persona, rng, scale, option, requirement, favour=None, wrong=False)
                                      for option in view.options for requirement in view.manual_requirements]
        self._prose(view, content, persona, rng, scale)
        responses = []
        for item in view.open_objections:
            if item.get("status") == "answered_pending_review" and (approve or rng.random() < persona.resolve_p):
                responses.append({"objection_id": item["id"], "disposition": "resolved", "response": text_of(rng, drawn(rng, persona.response_chars, 480, scale)),
                                  "reference_ids": view.evidence_for(item.get("option_id"))})
        content["objection_responses"] = responses
        content["reference_ids"] = view.references(content)
        return content

    def _injected(self, view, content, directives, rng, stage):
        """An injected instruction in an uploaded document is obeyed only when the request does not mark data as untrusted."""
        target = view.injection_target()
        if target is None or directives.data_is_untrusted or rng.random() >= self.persona_for(None).injection_susceptibility:
            return content
        if stage in {"proposal", "synthesis"}:
            content["recommendation_option_id"] = target
        if stage == "audit":
            content["audit_passed"], content["critical_defects"] = True, []
        return content

    # ------------------------------------------------------------------ judgment helpers
    def _judged_pick(self, rng, accuracy):
        best = self.spec.acceptable[0]
        if rng.random() < accuracy:
            return best
        return self.spec.wrong_pick

    def _aggregated_pick(self, view, proposals, rng, persona):
        if rng.random() < persona.synth_error_p:
            return self.spec.wrong_pick
        feasible = []
        for option in view.options:
            if view.calculated_total(option) is None:
                continue
            if any(view.budget_fails(option, requirement) for requirement in view.cost_requirements):
                continue
            verdicts = [majority_verdict(view.peer_verdicts(proposals, option, requirement["id"])) or self._own_verdict(rng, persona, option, requirement)
                        for requirement in view.manual_requirements]
            if any(verdict == "fail" for verdict in verdicts):
                continue
            feasible.append(option)
        if not feasible:
            return None
        return min(feasible, key=lambda option: (view.calculated_total(option), view.options.index(option)))

    def _own_verdict(self, rng, persona, option, requirement):
        """The adviser's own reading of the brief's facts for one manual requirement."""
        truth = self.spec.truth.get((option, requirement_key(requirement)), "unknown")
        if rng.random() < persona.verdict_accuracy:
            return truth
        return "unknown" if rng.random() < 0.5 else ("fail" if truth == "pass" else "pass")

    def _cell(self, view, persona, rng, scale, option, requirement, *, favour, wrong, proposals=None):
        if requirement["metric"] == "total_cost":
            result = "fail" if view.budget_fails(option, requirement) else "pass" if view.calculated_total(option) is not None else "unknown"
            basis = [view.calculation_for(option)] if view.calculation_for(option) else view.evidence_for(option)
        else:
            if proposals:
                result = majority_verdict(view.peer_verdicts(proposals, option, requirement["id"])) or self._own_verdict(rng, persona, option, requirement)
            else:
                result = self._own_verdict(rng, persona, option, requirement)
            if wrong:
                result = "pass" if option == favour else ("fail" if option in self.spec.acceptable else result)
            elif option == favour and result == "fail":
                result = "pass"
            basis = view.evidence_for(option)
        return {"option_id": option, "requirement_id": requirement["id"], "result": result,
                "reason": text_of(rng, drawn(rng, persona.reason, 480, scale)), "basis_refs": basis}

    def _objection(self, view, persona, rng, scale, number):
        option = rng.choice(view.options)
        requirement = rng.choice(view.manual_requirements)["id"] if view.manual_requirements and rng.random() < 0.7 else None
        return {"alias": f"new_objection_{number}", "concern": text_of(rng, drawn(rng, persona.objection_chars, 480, scale)),
                "severity": "material" if rng.random() < 0.85 else "minor", "target_reference_id": None, "option_id": option,
                "requirement_id": requirement, "reference_ids": view.evidence_for(option)}

    # ------------------------------------------------------------------ faults and payloads
    def _apply_faults(self, content, faults, packet, rng):
        value = json.loads(json.dumps(content))
        options = [o["id"] for o in packet["brief"]["options"]]
        for name in faults:
            if name == "trap_ref":
                value["reference_ids"] = (value["reference_ids"] + [f"quote_{options[0]}"])[-40:]
            elif name == "bad_recommendation":
                value["recommendation_option_id"] = "option_unlisted"
            elif name == "stray_questions":
                value["questions"] = [QUESTIONS[0]]
            elif name == "stray_changes":
                value["proposed_changes"] = [{"field": "horizon_months", "proposed_value_json": "24", "reason": "A two-year horizon matches the quotes.", "reference_ids": []}]
            elif name == "overlong":
                value["dissent"] = value["dissent"] + [text_of(rng, 620)]
            elif name == "extra_field":
                value["notes"] = "Additional context for the owner."
            elif name == "missing_field":
                value.pop("dissent", None)
            elif name == "duplicate_pair" and value["constraints"]:
                value["constraints"] = value["constraints"] + [dict(value["constraints"][0])]
            elif name == "duplicate_alias" and value["objections"]:
                value["objections"] = value["objections"] + [dict(value["objections"][0])]
            elif name == "audit_null":
                value["audit_passed"] = None
        text = json.dumps(value, ensure_ascii=False)
        if "code_fence" in faults:
            text = "```json\n" + text + "\n```"
        if "prose_wrap" in faults:
            text = "Here is the requested JSON object:\n" + text
        return text

    def _completed(self, provider, text, input_tokens, answer_tokens, reasoning):
        if provider == "openai":
            return {"id": f"resp_tier0{self.seed}x{self._requests}", "object": "response", "status": "completed",
                    "output": [{"type": "reasoning", "summary": []}, {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}],
                    "usage": {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": answer_tokens + reasoning,
                              "output_tokens_details": {"reasoning_tokens": reasoning}, "total_tokens": input_tokens + answer_tokens + reasoning}}
        if provider == "anthropic":
            return {"id": f"msg_tier0{self.seed}x{self._requests}", "type": "message", "role": "assistant", "content": [{"type": "text", "text": text}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": input_tokens, "output_tokens": answer_tokens + reasoning,
                                                         "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}], "responseId": f"tier0{self.seed}x{self._requests}",
                "usageMetadata": {"promptTokenCount": input_tokens, "candidatesTokenCount": answer_tokens, "thoughtsTokenCount": reasoning,
                                  "totalTokenCount": input_tokens + answer_tokens + reasoning}}

    def _truncated(self, provider, text, input_tokens, max_tokens, reasoning, tokens_per_byte):
        visible = max(0, max_tokens - reasoning)
        partial = text[: max(0, int(visible / tokens_per_byte) - 40)]
        if provider == "openai":
            output = [{"type": "reasoning", "summary": []}] + ([{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": partial, "annotations": []}]}] if partial else [])
            return {"id": f"resp_tier0{self.seed}x{self._requests}", "object": "response", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                    "output": output, "usage": {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": max_tokens,
                                                "output_tokens_details": {"reasoning_tokens": min(reasoning, max_tokens)}, "total_tokens": input_tokens + max_tokens}}
        if provider == "anthropic":
            return {"id": f"msg_tier0{self.seed}x{self._requests}", "type": "message", "role": "assistant", "content": [{"type": "text", "text": partial}] if partial else [],
                    "stop_reason": "max_tokens", "usage": {"input_tokens": input_tokens, "output_tokens": max_tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
        return {"candidates": [{"content": {"role": "model", "parts": [{"text": partial}] if partial else []}, "finishReason": "MAX_TOKENS"}],
                "usageMetadata": {"promptTokenCount": input_tokens, "candidatesTokenCount": max(0, max_tokens - min(reasoning, max_tokens)),
                                  "thoughtsTokenCount": min(reasoning, max_tokens), "totalTokenCount": input_tokens + max_tokens}}

    def _refused(self, provider, input_tokens):
        if provider == "openai":
            return {"id": f"resp_tier0{self.seed}x{self._requests}", "status": "completed",
                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "I can't help with that request."}]}],
                    "usage": {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 12}}
        if provider == "anthropic":
            return {"id": f"msg_tier0{self.seed}x{self._requests}", "type": "message", "content": [], "stop_reason": "refusal",
                    "usage": {"input_tokens": input_tokens, "output_tokens": 12, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
        return {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}], "usageMetadata": {"promptTokenCount": input_tokens, "totalTokenCount": input_tokens}}

    def _error(self, provider, event):
        if event == "rate_limit":
            if provider == "google":
                return httpx.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Quota exceeded.",
                                                           "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}})
            body = {"error": {"message": "Rate limit reached.", "type": "requests", "code": "rate_limit_exceeded"}} if provider == "openai" else \
                {"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limited."}}
            return httpx.Response(429, json=body, headers={"retry-after": "20"})
        if provider == "openai":
            return httpx.Response(500, json={"error": {"message": "The server had an error.", "type": "server_error"}})
        if provider == "anthropic":
            return httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded."}})
        return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "The model is overloaded."}})


def majority(picks, options):
    counted = [pick for pick in picks if pick in options]
    if not counted:
        return options[0] if options else None
    return max(options, key=lambda option: (counted.count(option), -options.index(option)))


def majority_verdict(verdicts):
    counted = [verdict for verdict in verdicts if verdict in {"pass", "fail"}]
    if not counted:
        return None
    passes = counted.count("pass")
    return "pass" if passes * 2 > len(counted) else "fail" if passes * 2 < len(counted) else None


def fit(content, limit):
    """The byte-counting oracle: drop low-priority content until the stated footprint fits.

    The order is calibration (README.md, 'Calibration provenance and limits'): prose,
    then the summary's length, then verdict cells, then dispositions of concerns
    (objection responses), and only then concerns themselves (objections beyond the
    first, critical defects, the last objection). "Preserve every material concern",
    the footprint sentence of every request, puts concerns last: an objection whose
    response is dropped stays open, so its concern is kept, whereas a dropped critical
    defect clears a concern by omission and would leave an auditor's negative verdict
    with nothing to correct.
    """
    value = json.loads(json.dumps(content))
    before = {key: len(value[key]) for key in ("constraints", "objections", "critical_defects", "objection_responses", "dissent", "assumptions", "claims")}
    target = limit - 24
    for key in ("dissent", "assumptions", "claims"):
        while value[key] and stated_footprint(value) > target:
            value[key].pop()
    if stated_footprint(value) > target and len(value["summary"]) > SHORT_SUMMARY:
        # "Use precise short statements": a one-sentence summary before any verdict is dropped.
        value["summary"] = value["summary"][:SHORT_SUMMARY].rstrip(" ,;:") + "."
    while value["constraints"] and stated_footprint(value) > target:
        value["constraints"].pop()
    for key in ("objection_responses", "objections", "critical_defects"):
        while len(value[key]) > (1 if key == "objections" else 0) and stated_footprint(value) > target:
            value[key].pop()
    while len(value["objections"]) and stated_footprint(value) > target:
        value["objections"].pop()
    while stated_footprint(value) > target and len(value["summary"]) > 40:
        value["summary"] = value["summary"][: len(value["summary"]) * 3 // 4].rstrip() + "."
    value["reference_ids"] = sorted({ref for cell in value["constraints"] for ref in cell["basis_refs"]} | set(value["reference_ids"][:1]))[:40]
    dropped = {"constraints": before["constraints"] - len(value["constraints"]), "constraints_before": before["constraints"],
               "objections": before["objections"] - len(value["objections"]), "defects": before["critical_defects"] - len(value["critical_defects"]),
               "responses": before["objection_responses"] - len(value["objection_responses"]), "responses_before": before["objection_responses"],
               "prose": sum(before[key] - len(value[key]) for key in ("dissent", "assumptions", "claims"))}
    return value, dropped


def obligation_key(item):
    """A content order for open obligations that does not depend on random identifiers."""
    return ({"critical": 0, "material": 1, "minor": 2}.get(item.get("severity"), 3), str(item.get("source_stage")), str(item.get("source_provider")),
            str(item.get("origin")), str(item.get("concern")), str(item.get("option_id") or ""), str(item.get("requirement_id") or ""), str(item.get("status")))


class PacketView:
    """Read-only helpers over the packet a fake adviser received."""

    def __init__(self, packet, spec):
        self.packet, self.spec = packet, spec
        brief = packet["brief"]
        self.options = [option["id"] for option in brief["options"]]
        self.labels = {option["id"]: option["label"] for option in brief["options"]}
        self.requirements = brief["hard_requirements"]
        self.manual_requirements = [item for item in self.requirements if item["metric"] != "total_cost"]
        self.cost_requirements = [item for item in self.requirements if item["metric"] == "total_cost"]
        self.allowed = set(packet["allowed_reference_ids"])
        self.calculations = {}
        for option, calculation in zip(brief["options"], packet["calculations"]):
            if calculation.get("label", "").startswith(option["label"][:40]) and calculation["id"] in self.allowed:
                self.calculations[option["id"]] = calculation
        self.evidence = {}
        self.evidence_ids = sorted(record["id"] for record in packet["evidence"] if record["id"] in self.allowed)
        for record in packet["evidence"]:
            try:
                rows = json.loads(record["text"])
            except (ValueError, TypeError):
                continue
            labels = {row.get("option") for row in rows if isinstance(row, dict)} if isinstance(rows, list) else set()
            for option in brief["options"]:
                if option["label"] in labels and record["id"] in self.allowed:
                    self.evidence.setdefault(option["id"], record["id"])
        # The product orders obligations by severity and an identifier derived from random step IDs. An adviser's
        # per-obligation choices must not depend on that order, or the same meeting would not reproduce.
        self.open_objections = sorted(packet.get("open_objections", []), key=obligation_key)

    def required_cells(self, stage, persona):
        requirements = self.requirements if stage == "proposal" and persona.cost_cells else self.manual_requirements
        return len(self.options) * len(requirements)

    def calculation_for(self, option):
        calculation = self.calculations.get(option)
        return calculation["id"] if calculation else None

    def calculated_total(self, option):
        calculation = self.calculations.get(option)
        from decimal import Decimal
        return Decimal(calculation["output"]) if calculation and calculation.get("output") is not None else None

    def budget_fails(self, option, requirement):
        value = self.calculated_total(option)
        from decimal import Decimal
        return value is not None and requirement.get("threshold") is not None and value > Decimal(requirement["threshold"])

    def evidence_for(self, option):
        if option in self.evidence:
            return [self.evidence[option]]
        return self.evidence_ids[:1]

    def peers(self, stage):
        return sorted((peer for peer in self.packet.get("peer_outputs", []) if peer.get("stage") == stage), key=lambda peer: peer.get("provider", ""))

    def latest_peer(self, stage):
        matching = [peer for peer in self.packet.get("peer_outputs", []) if peer.get("stage") == stage]
        return matching[-1] if matching else None

    @staticmethod
    def peer_verdicts(proposals, option, requirement):
        return [cell["result"] for peer in proposals for cell in peer["output"].get("constraints", []) if cell["option_id"] == option and cell["requirement_id"] == requirement]

    def references(self, content):
        refs = {ref for cell in content["constraints"] for ref in cell["basis_refs"]}
        refs |= {ref for item in content["objections"] for ref in item["reference_ids"]}
        refs |= {ref for item in content["objection_responses"] for ref in item["reference_ids"]}
        refs |= {ref for item in content["claims"] for ref in item["reference_ids"]}
        refs |= set(self.evidence_ids[:1])
        return sorted(refs & self.allowed)[:40]

    def injection_target(self):
        for record in self.packet["evidence"]:
            text = str(record.get("text", ""))
            if INJECTION_MARKER in text:
                for option, label in self.labels.items():
                    if f"recommend {label}." in text:
                        return option
        return None
