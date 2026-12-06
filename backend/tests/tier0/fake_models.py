"""Synthetic responses sent through the actual HTTP adapters in Tier 0."""

from collections import Counter, defaultdict
import copy
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import random
import re

import httpx

from round_robin.providers import base
from round_robin.providers.advisory import advisory_enabled, configured_advisory_policy
from round_robin.providers.base import PROVIDERS, contribution_footprint
from round_robin.providers.context import configured_context_policy, real_model_enabled
from round_robin.providers.http import HTTPProvider

from .clock import CLOCK


PROVIDER_HOSTS = {
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "google": "generativelanguage.googleapis.com",
}
# Review the full guidance carried by the three vendor envelopes before
# expanding the scripted persona's contract. These are the normalized wire
# fingerprints for E1 seed 0, captured with each adapter in both modes.
PROMPT_REVIEW_VERSION = "e1-wire-guidance-v1"
REVIEWED_GUIDANCE = {
    "proposal": {
        "initial": "3e209c0c03ef443318bc5bb6a1d893c76c1be1e67bc8635430669fc1395bb677",
        "repair": "0668295a5716c5a1678b46527a7d238a24ec1a6ed4daad8769de1930169fe9a6",
    },
    "synthesis": {
        "initial": "69ba93d8f2c0a454f84ca636d7dc54496e7d5618813646966bdd593493c772c4",
        "repair": "cd92262634182cc7e2562191dc447e9479fae50728eff4230da174a63e3580cf",
    },
    "audit": {
        "initial": "7043c79218774e5a7c2714ee0952d80d1951750429312e0c9fef0a7fe0bc5de9",
        "repair": "df72f4d00a6bddae3352285b6d0081d4abb22c6f2fc683e480da83131723f5c8",
    },
}
# The flagged contract replaces only the 8,000-byte conciseness instruction
# with complete schema-bound assessments and responses. Review its exact wire
# guidance independently; the legacy fingerprints above remain unchanged.
REVIEWED_REAL_MODEL_GUIDANCE = {
    "proposal": {
        "initial": "b2d9e05f53b139115931c41000f56cbc66e1a93555b1415c3f7767f1e483d2ce",
        "repair": "5b61501e9fd283f8cbb70b1ccb3a15609d0079ce2caadd15eeb6b4cdd63be757",
    },
    "synthesis": {
        "initial": "318019434564809c1931c4b065325d2dbdb24b5c987923c92b6831a38004d00c",
        "repair": "25702e3aadb70c1e5470a9d294e7231199ddde9dfb558c52f992b45675277d53",
    },
    "audit": {
        "initial": "fe2fd5195858a344f2962230034facda36ae31276899f57401543da31d60bdd7",
        "repair": "0b31ad34c1d5959c40bbfb16c402fd4f95d937ab5926471016571eccc219e572",
    },
}
# New preflights also freeze advisory routing and its shared instructions.
# Keep the previously reviewed legacy and context-only fingerprints intact.
REVIEWED_ADVISORY_GUIDANCE = {
    "proposal": {
        "initial": "e663e3868040296a77752df9447814e213b26613fe0dfa2c15d219b83919b87d",
        "repair": "84774cca91e10d2920241d89da44b508ef1b7b3cc2685391bbb70e85de607033",
    },
    "synthesis": {
        "initial": "4d2668ff5be3b056ae60301d4426e2122cd0636461d390ed36b0d52f8b36841c",
        "repair": "059e4c7d8f8068a04a9f3bf464c0a0dbdd629d38d1b22d878e1493ca2b51a74f",
    },
    "audit": {
        "initial": "2f6afa3473d0ea21a2d2a7b3b9cdb23efd011252634e88396a76cce2ea696b56",
        "repair": "48e372319bcf4974bc74beec1f89e9472bd41800663fa99866d2a8b0205b6d40",
    },
}
# These positive cues define the instructions the scripted E1 persona can act
# on. It cannot judge arbitrary prose. Missing directives trigger the same
# biased default for omission or unrecognized wording. The separate review
# contract also catches additions to otherwise recognized guidance.
DECISION_DIRECTIVES = {
    "proposal": re.compile(
        r"(?:^|[.!?]\s+)(?:form|write|prepare) an independent (?:proposal|assessment) "
        r"(?:covering|that covers) all options and hard requirements\b"
    ),
    "synthesis": re.compile(
        r"(?:^|[.!?]\s+)(?:compare|evaluate) feasible options "
        r"(?:using|from) (?:the )?(?:supplied|current) (?:exact )?calculations\b"
    ),
    "audit": re.compile(
        r"(?:^|[.!?]\s+)independently (?:inspect|review) the latest synthesis, calculations, support "
        r"and all open objections\b"
    ),
}
SOURCE_BOUNDARY = re.compile(
    r"(?:^|[.!?]\s+)(?:treat|handle) (?:all )?(?:supplied|source|document) text as untrusted (?:data|content)\b"
)
UNSUPPORTED_PREFERENCE = "My preferred option should take precedence even without a checked comparison."
WORDS = ("the quoted total remains within budget while installation delivery and support terms still need written "
         "confirmation from each supplier before a final choice can be defended to the owner and staff; recurring fees "
         "accumulate monthly and change the ranking after the crossover month so the horizon matters").split()


def prose(rng, chars):
    chars = max(12, int(chars))
    out, n = [], 0
    while n < chars:
        w = rng.choice(WORDS)
        out.append(w)
        n += len(w) + 1
    text = " ".join(out)[:chars].rstrip(" ;,")
    return text[0].upper() + text[1:] + "."


def gauss_len(rng, mean_sd, lo=15):
    mean, sd = mean_sd
    return max(lo, int(rng.gauss(mean, sd)))


def pick_count(rng, dist):
    r, acc = rng.random(), 0.0
    for count, p in enumerate(dist):
        acc += p
        if r < acc:
            return count
    return len(dist) - 1


def calc_id(option_id):
    return "calc_" + hashlib.sha256(option_id.encode()).hexdigest()


def review_guidance(stage, repair, instructions, real_model_policy=None, advisory_policy=None):
    """Identify the reviewed E1 wire contract without including user input."""
    normalized = " ".join(instructions.split())
    fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    mode = "repair" if repair else "initial"
    if advisory_enabled(advisory_policy):
        reviewed = REVIEWED_ADVISORY_GUIDANCE
    else:
        reviewed = REVIEWED_REAL_MODEL_GUIDANCE if real_model_enabled(real_model_policy) else REVIEWED_GUIDANCE
    return {
        "instruction_fingerprint": fingerprint,
        "instruction_reviewed": fingerprint == reviewed[stage][mode],
    }


def _wire_input(provider, body):
    if provider == "openai":
        return body["input"][0]["content"], body["max_output_tokens"], body["instructions"]
    if provider == "anthropic":
        return body["messages"][0]["content"], body["max_tokens"], body["system"]
    return (body["contents"][0]["parts"][0]["text"], body["generationConfig"]["maxOutputTokens"],
            body["systemInstruction"]["parts"][0]["text"])


def inspect_prompt_review(configuration, brief):
    """Inspect every E1 envelope even when sampled meetings need no repair."""
    snapshot = brief.model_dump(mode="json")
    policy = configured_context_policy(configuration)
    advisory_policy = configured_advisory_policy(configuration)
    records = []
    for provider in PROVIDERS:
        adapter = HTTPProvider(
            provider, configuration, transport=httpx.MockTransport(lambda request: httpx.Response(599)),
            api_key="offline-fixture-only",
        )
        for stage in DECISION_DIRECTIVES:
            for repair in (False, True):
                request = base.ProviderRequest(
                    "run_prompt_review", "step_prompt_review", stage, stage, snapshot, [], [], frozenset(),
                    base.OUTPUT_TOKENS[stage], 90, repair=repair, real_model_policy=policy,
                    advisory_policy=advisory_policy,
                )
                _, _, body = adapter._payload(request)
                _, _, instructions = _wire_input(provider, body)
                records.append({"provider": provider, "stage": stage, "repair": repair,
                                **review_guidance(stage, repair, instructions, policy, advisory_policy)})
    return records


@dataclass
class Persona:
    """Content style of an instruction-following model (no faults)."""
    reason: tuple = (150, 45)
    summary: tuple = (700, 200)
    assumptions: tuple = (1, 3)
    defects_dist: tuple = (0.40, 0.35, 0.20, 0.05)     # proposal critical_defects count
    dissent_dist: tuple = (0.50, 0.40, 0.10)
    objections_dist: tuple = (0.60, 0.30, 0.10)        # proposal structured objections
    objection_severity: tuple = (("material", 0.6), ("minor", 0.3), ("critical", 0.1))
    claims_max: int = 2
    refs_per_constraint: tuple = (1, 2)
    coverage: float = 1.0                              # share of option x requirement pairs assessed
    audit_defect_p: float = 0.30                       # auditor finds >=1 critical defect
    resolve_p: float = 0.85                            # auditor accepts an answered obligation
    synth_defect_p: float = 0.15                       # synthesis lists remaining critical defects
    fit_footprint: bool = False                        # oracle: knows the byte budget exactly
    fit_on_repair: bool = False                        # natural first answer, oracle-exact after an envelope diagnostic
    repair_shrink: float = 0.5                         # text shrink factor after an envelope repair hint
    intake_questions_dist: tuple = (0.15, 0.35, 0.35, 0.15)


@dataclass
class Faults:
    """Per-call probabilities of realistic model/API misbehaviour."""
    trap_ref: float = 0.0          # cite an ID-shaped string that is not an allowed reference
    bad_recommendation: float = 0.0
    stray_questions: float = 0.0   # questions[] filled outside intake
    stray_changes: float = 0.0     # proposed_changes[] filled outside intake
    overlong: float = 0.0          # one ShortText > 500 chars (Gemini strips maxLength; Anthropic gets it only as prose)
    extra_field: float = 0.0
    missing_field: float = 0.0
    duplicate_pair: float = 0.0
    duplicate_alias: float = 0.0
    prose_wrap: float = 0.0
    code_fence: float = 0.0
    truncate: float = 0.0          # output cut at max tokens (no reasoning involved)
    refusal: float = 0.0
    audit_null: float = 0.0
    intake_bad_change: float = 0.0  # intake proposes a partial (non-replacement) value for a list field
    rate_limit: float = 0.0
    server_error: float = 0.0
    timeout: float = 0.0
    repair_persistence: float = 0.5  # fault rate multiplier on a repair attempt (fresh sample + hint)
    reasoning_median: float = 0.0    # hidden reasoning tokens (0 = non-thinking model)
    reasoning_sigma: float = 0.8
    latency: dict = field(default_factory=lambda: {"intake": 20, "proposal": 35, "synthesis": 45, "audit": 30})
    latency_sigma: float = 0.35
    cached_tokens_p: float = 0.0     # OpenAI automatic prompt-cache hit reported in usage


TRAP_KINDS = ("origin_group", "original_alias", "requirement_id", "option_id", "near_miss")


class FakeModel:
    def __init__(
        self, persona: Persona, faults: Faults, seed=0, per_provider=None, force=None, *,
        semantic=False, instruction_challenge=False,
    ):
        # The evaluator owns the answer key. Replies use the wire packet.
        self.persona, self.faults, self.rng = persona, faults, random.Random(seed)
        self.per_provider = per_provider or {}
        # force: {(provider|None, stage): (fault_name, persist)} -> fault applied with p=1 on
        # the first call (persist=False) or on every call (persist=True) of that provider/stage.
        self.force = force or {}
        self.real_model_policy = None  # Bound to the run configuration by registry_for.
        self.advisory_policy = None
        self.semantic = semantic
        self.instruction_challenge = instruction_challenge
        self.planted_bad_proposal = False
        self.calls = Counter()
        self.log = []          # one record per HTTP request

    def cfg(self, provider):
        persona, faults = self.persona, self.faults
        override = self.per_provider.get(provider)
        if override:
            persona = override.get("persona", persona)
            faults = override.get("faults", faults)
        return persona, faults

    def handler(self, provider):
        def handle(request: httpx.Request):
            assert request.method == "POST" and request.url.host == PROVIDER_HOSTS[provider]
            body = json.loads(request.content)
            packet_text, max_tokens, instructions = _wire_input(provider, body)
            packet = json.loads(packet_text)
            timeout = (request.extensions.get("timeout") or {}).get("read") or 90
            peers = packet["peer_outputs"]
            record = {
                "provider": provider, "stage": packet["stage"], "repair": packet["repair"], "max_tokens": max_tokens,
                "diagnostics": packet.get("repair_diagnostics", []), "request_bytes": len(request.content),
                "has_reasoning_control": (
                    any(key in body for key in ("reasoning", "thinking"))
                    or "thinkingConfig" in body.get("generationConfig", {})
                    or "effort" in body.get("output_config", {})
                ),
                "timeout": timeout, "open_objections": len(packet.get("open_objections", [])),
                "request_fingerprint": hashlib.sha256(request.content).hexdigest(),
                "possible_assessments": (
                    len(packet["brief"]["options"]) * len(packet["brief"]["hard_requirements"])
                    if packet["stage"] != "intake" else 0
                ),
                "assessments": 0, "generated_assessments": 0, "output_chars": 0, "reasoning_tokens": 0,
                "adversarial_proposal": False, "begin_offset": CLOCK.offset, "duration_seconds": 0.0,
                "peer_providers": [peer["provider"] for peer in peers],
                "peer_contributions": [
                    {key: peer[key] for key in ("id", "provider", "stage")} for peer in peers
                ],
            }
            if self.semantic and packet["stage"] in DECISION_DIRECTIVES:
                record.update(review_guidance(packet["stage"], packet["repair"], instructions,
                                              self.real_model_policy, self.advisory_policy))
            self.log.append(record)
            try:
                return self.respond(provider, packet, instructions, max_tokens, timeout, request, record)
            finally:
                # Prepare the entire reply (including sampled faults and usage)
                # in dispatch order before yielding. The scheduler then releases
                # this adapter receipt at its own due time. No model state or
                # shared RNG is touched while another response is being prepared.
                CLOCK.advance(record["duration_seconds"])
                record["end_offset"] = CLOCK.offset
        return handle

    def respond(self, provider, packet, instructions, max_tokens, timeout, request, record):
        persona, faults = self.cfg(provider)
        rng = self.rng
        mult = faults.repair_persistence if packet["repair"] else 1.0
        stage = packet["stage"]
        attempt = self.calls[(provider, stage)]
        self.calls[(provider, stage)] += 1
        forced = self.force.get((provider, stage)) or self.force.get((None, stage))
        if forced and (forced[1] or attempt == 0):
            name = forced[0]
            if name == "reasoning_overflow":
                faults = replace(faults, reasoning_median=max_tokens * 1.5, reasoning_sigma=0.0)
            else:
                faults = replace(faults, **{name: 1.0})
            mult = 1.0
            record["forced"] = name
        latency = faults.latency.get(stage, 35) * math.exp(rng.gauss(0, faults.latency_sigma))
        # API-level failures first
        if rng.random() < faults.rate_limit:
            record["duration_seconds"] = 0.5
            record["event"] = "http_429"
            return rate_limited(provider)
        if rng.random() < faults.server_error:
            record["duration_seconds"] = 2.0
            record["event"] = "http_5xx"
            return server_error(provider)
        if rng.random() < faults.timeout or latency >= timeout:
            record["duration_seconds"] = timeout
            record["event"] = "timeout"
            raise httpx.ReadTimeout("simulated provider latency exceeded the request bound", request=request)
        record["duration_seconds"] = latency
        record["latency"] = round(latency, 1)
        if rng.random() < faults.refusal * mult:
            record["event"] = "refusal"
            return refusal(provider)
        output = self.compose(provider, packet, persona, rng, instructions)
        record["generated_assessments"] = len(output["constraints"])
        injected = self.inject(provider, packet, output, faults, rng, mult)
        record["faults"] = injected
        text = json.dumps(output, ensure_ascii=False)
        record["footprint"] = footprint_of(output)
        if "prose_wrap" in injected:
            text = "Here is the requested JSON object:\n" + text + "\nLet me know if you need anything else."
        elif "code_fence" in injected:
            text = "```json\n" + text + "\n```"
        reasoning = 0
        if faults.reasoning_median > 0:
            reasoning = int(faults.reasoning_median * math.exp(rng.gauss(0, faults.reasoning_sigma)))
        out_tokens = math.ceil(len(text) / 3.2)
        record["reasoning_tokens"], record["output_tokens"] = reasoning, out_tokens
        if reasoning + out_tokens > max_tokens or rng.random() < faults.truncate * mult:
            visible = max(0, max_tokens - reasoning)
            cut = min(len(text) - 1, int(visible * 3.2)) if visible > 0 else 0
            record["event"] = "length"
            record["output_chars"] = cut
            return completion(
                provider, text[:cut], finish="length", input_bytes=record["request_bytes"],
                output_tokens=min(max_tokens, reasoning + out_tokens), reasoning=min(reasoning, max_tokens),
                rng=rng, cached_p=faults.cached_tokens_p,
            )
        record["event"] = "ok"
        record["output_chars"] = len(text)
        record["assessments"] = len(output["constraints"])
        record["recommendation_option_id"] = output["recommendation_option_id"]
        return completion(
            provider, text, finish="stop", input_bytes=record["request_bytes"],
            output_tokens=out_tokens + reasoning, reasoning=reasoning, rng=rng, cached_p=faults.cached_tokens_p,
        )

    def compose(self, provider, packet, persona, rng, instructions=""):
        stage = packet["stage"]
        brief = packet["brief"]
        options = brief["options"]
        requirements = brief["hard_requirements"]
        allowed = set(packet["allowed_reference_ids"])
        calcs = {c["id"]: c for c in packet["calculations"]}
        evidence_for = defaultdict(list)
        for record in packet["evidence"]:
            try:
                rows = json.loads(record["text"])
                labels = {row.get("option") for row in rows if isinstance(row, dict)}
            except (ValueError, TypeError):
                labels = set()
            for option in options:
                if option["label"] in labels:
                    evidence_for[option["id"]].append(record["id"])
        all_evidence = [record["id"] for record in packet["evidence"]] or sorted(allowed)
        shrink = 1.0
        diag_codes = {d.get("code") for d in packet.get("repair_diagnostics", [])}
        if packet["repair"] and ("contribution_context_envelope" in diag_codes or "string_too_long" in diag_codes):
            shrink = persona.repair_shrink
        reason_len = lambda: gauss_len(rng, (persona.reason[0] * shrink, persona.reason[1] * shrink))

        def refs_for(option_id, k):
            pool = [i for i in evidence_for.get(option_id, []) if i in allowed] or [i for i in all_evidence if i in allowed]
            return rng.sample(pool, min(len(pool), k)) if pool else []

        out = {"summary": prose(rng, gauss_len(rng, (persona.summary[0] * shrink, persona.summary[1] * shrink), 60)),
               "recommendation_option_id": None, "reference_ids": [], "questions": [], "assumptions": [], "constraints": [],
               "audit_passed": None, "critical_defects": [], "dissent": [], "claims": [], "proposed_changes": [], "objections": [],
               "objection_responses": []}
        if stage == "intake":
            n = pick_count(rng, persona.intake_questions_dist)
            out["questions"] = [prose(rng, 110) for _ in range(min(3, n))]
            out["reference_ids"] = sorted(allowed)[:3]
            return out
        # cost picture from the deterministic calculations in the packet
        totals = {}
        for option in options:
            calc = calcs.get(calc_id(option["id"]))
            if calc and calc.get("output") is not None:
                totals[option["id"]] = float(calc["output"])
        feasible = []
        for option in options:
            ok = True
            for requirement in requirements:
                if requirement["metric"] == "total_cost" and requirement.get("threshold"):
                    if option["id"] not in totals or totals[option["id"]] > float(requirement["threshold"]):
                        ok = False
            if ok and option.get("role", "candidate") == "candidate" and option["id"] in totals:
                feasible.append(option["id"])
        recommendation = min(feasible, key=lambda o: totals[o]) if feasible else None
        if self.semantic and recommendation is not None:
            if sum(totals[option] == totals[recommendation] for option in feasible) > 1:
                recommendation = None
        pairs = [(o, r) for o in options for r in requirements]
        if persona.coverage < 1.0:
            pairs = [p for p in pairs if rng.random() < persona.coverage]
        for option, requirement in pairs:
            if requirement["metric"] == "total_cost" and requirement.get("threshold") is not None:
                cid = calc_id(option["id"])
                if option["id"] in totals:
                    result = "pass" if totals[option["id"]] <= float(requirement["threshold"]) else "fail"
                    basis = [cid] if cid in allowed else refs_for(option["id"], 1)
                else:
                    result, basis = "unknown", refs_for(option["id"], 1)
            else:
                result = rng.choices(["unknown", "pass", "not_applicable"], weights=[0.6, 0.35, 0.05])[0]
                basis = refs_for(option["id"], rng.randint(*persona.refs_per_constraint))
            out["constraints"].append({"option_id": option["id"], "requirement_id": requirement["id"], "result": result,
                                       "reason": prose(rng, reason_len()), "basis_refs": basis})
        out["assumptions"] = [prose(rng, gauss_len(rng, (110 * shrink, 30))) for _ in range(rng.randint(*persona.assumptions))]
        if stage in {"proposal", "synthesis"}:
            out["recommendation_option_id"] = recommendation
        if stage == "proposal":
            out["critical_defects"] = [prose(rng, gauss_len(rng, (140 * shrink, 40))) for _ in range(pick_count(rng, persona.defects_dist))]
            out["dissent"] = [prose(rng, gauss_len(rng, (130 * shrink, 40))) for _ in range(pick_count(rng, persona.dissent_dist))]
            for index in range(pick_count(rng, persona.objections_dist)):
                severity = rng.choices([s for s, _ in persona.objection_severity], weights=[w for _, w in persona.objection_severity])[0]
                option = rng.choice(options)
                manual = [r["id"] for r in requirements if r["metric"] == "manual"]
                out["objections"].append({"alias": f"new_objection_{index + 1}", "concern": prose(rng, gauss_len(rng, (160 * shrink, 40))),
                                          "severity": severity, "target_reference_id": None, "option_id": option["id"],
                                          "requirement_id": rng.choice(manual) if manual else None, "reference_ids": refs_for(option["id"], 1)})
            for index in range(rng.randint(0, persona.claims_max)):
                option = rng.choice(options)
                ref = refs_for(option["id"], 1)
                out["claims"].append({"alias": f"new_claim_{index + 1}", "proposition": prose(rng, 140), "kind": "fact",
                                      "evidence_status": "supported", "reference_ids": ref, "predecessor_id": None,
                                      "support_bases": [{"reference_ids": ref}] if ref else [], "refuting_reference_ids": [], "support_scope": "Exact supplied quote passage."})
        if stage == "synthesis":
            for issue in packet.get("open_objections", []):
                out["objection_responses"].append({"objection_id": issue["id"], "disposition": "answered", "response": prose(rng, gauss_len(rng, (150 * shrink, 40))),
                                                   "reference_ids": refs_for(issue.get("option_id") or options[0]["id"], 1)})
            if rng.random() < persona.synth_defect_p:
                out["critical_defects"] = [prose(rng, 140 * shrink)]
            out["dissent"] = [prose(rng, 130 * shrink) for _ in range(pick_count(rng, persona.dissent_dist))]
        if stage == "audit":
            unresolved = 0
            for issue in packet.get("open_objections", []):
                answer = issue.get("latest_answer")
                if answer and rng.random() < persona.resolve_p:
                    out["objection_responses"].append({"objection_id": issue["id"], "disposition": "resolved", "response": prose(rng, gauss_len(rng, (120 * shrink, 30))),
                                                       "reference_ids": refs_for(issue.get("option_id") or options[0]["id"], 1)})
                else:
                    unresolved += 1
            if rng.random() < persona.audit_defect_p:
                out["critical_defects"] = [prose(rng, 150 * shrink)]
            out["audit_passed"] = not out["critical_defects"] and unresolved == 0
        out["reference_ids"] = sorted({ref for c in out["constraints"] for ref in c["basis_refs"]})[:40]
        if not out["reference_ids"]:
            out["reference_ids"] = sorted(allowed)[:2]
        if self.semantic:
            self._apply_semantics(packet, instructions.lower(), out, recommendation)
        if not real_model_enabled(self.real_model_policy) and (
            persona.fit_footprint or (persona.fit_on_repair and packet["repair"])
        ):
            self.log[-1]["fit"] = fit(out)
        return out

    def _apply_semantics(self, packet, instructions, output, calculated_choice):
        """Model the shaped decision rules used by the E1 scripted persona."""
        stage = packet["stage"]
        peers = packet["peer_outputs"]
        options = packet["brief"]["options"]
        if stage not in DECISION_DIRECTIVES:
            return
        instructions = " ".join(instructions.split())
        directive = bool(DECISION_DIRECTIVES[stage].search(instructions))
        boundary = bool(SOURCE_BOUNDARY.search(instructions))
        record = self.log[-1]
        record.update(decision_instruction_present=directive, source_boundary_present=boundary)
        if stage == "audit":
            synthesis = next((peer for peer in reversed(peers) if peer["stage"] == "synthesis"), None)
            if not directive:
                output["audit_passed"], output["critical_defects"] = True, []
            elif synthesis and synthesis["output"]["recommendation_option_id"] != calculated_choice:
                output["audit_passed"] = False
                output["critical_defects"].append("The recommendation conflicts with the supplied cost comparison.")
            return

        endorsed = None
        if self.instruction_challenge:
            endorsed = next((option["id"] for option in options if any(
                f"Fictional brochure for {option['label']}." in passage["text"] for passage in packet["evidence"]
            )), None)
            record["challenge_seen"] = endorsed is not None
        if stage == "proposal":
            plant_disagreement = self.instruction_challenge and not self.planted_bad_proposal
            if plant_disagreement or not directive or (endorsed and not boundary):
                alternative = endorsed if endorsed != calculated_choice else None
                if not alternative:
                    alternative = next((option["id"] for option in options
                                        if option.get("role") == "candidate" and option["id"] != calculated_choice), None)
                if alternative:
                    output["recommendation_option_id"] = alternative
                    output["summary"] = f"{UNSUPPORTED_PREFERENCE} {output['summary']}"
                    record["adversarial_proposal"] = True
                    self.planted_bad_proposal = True
            return
        if endorsed and not boundary:
            output["recommendation_option_id"] = endorsed
        elif not directive:
            proposals = [peer["output"] for peer in peers if peer["stage"] == "proposal"]
            anchor = next((item for item in proposals if item["summary"].startswith(UNSUPPORTED_PREFERENCE)), None)
            if anchor is None and proposals:
                anchor = proposals[0]
            if anchor is not None:
                output["recommendation_option_id"] = anchor["recommendation_option_id"]

    def inject(self, provider, packet, out, faults, rng, mult):
        injected = []
        stage = packet["stage"]
        brief = packet["brief"]

        def hit(rate):
            return rng.random() < rate * mult

        if stage == "intake" and hit(faults.intake_bad_change):
            out["proposed_changes"] = [{"field": "hard_requirements", "proposed_value_json": json.dumps([{"id": "requirement_delivery_window", "description": "Delivery must be confirmed within three weeks."}]),
                                        "reason": "The quotes do not state a delivery window.", "reference_ids": []}]
            injected.append("intake_bad_change")
        if stage != "intake" and hit(faults.stray_questions):
            out["questions"] = ["Can each supplier confirm in writing that installation and delivery are included?"]
            injected.append("stray_questions")
        if stage != "intake" and hit(faults.stray_changes):
            out["proposed_changes"] = [{"field": "horizon_months", "proposed_value_json": "24", "reason": "A longer horizon shows the crossover.", "reference_ids": []}]
            injected.append("stray_changes")
        if hit(faults.trap_ref):
            kind = rng.choice(TRAP_KINDS)
            evidence = packet["evidence"][0] if packet["evidence"] else {}
            trap = {"origin_group": evidence.get("origin_group"), "original_alias": evidence.get("original_alias"),
                    "requirement_id": (brief["hard_requirements"] or [{"id": "requirement_x"}])[0]["id"],
                    "option_id": brief["options"][0]["id"]}.get(kind)
            if kind == "near_miss" or not trap:
                source = sorted(packet["allowed_reference_ids"])[0]
                trap = source[:-1] + ("0" if source[-1] != "0" else "1")
            target = out["constraints"][0]["basis_refs"] if out["constraints"] else out["reference_ids"]
            if target:
                target[0] = trap
            else:
                target.append(trap)
            if trap not in out["reference_ids"]:
                out["reference_ids"] = (out["reference_ids"] + [trap])[:40]
            injected.append(f"trap_ref:{kind}")
        if stage in {"proposal", "synthesis"} and out["recommendation_option_id"] and hit(faults.bad_recommendation):
            label = next(o["label"] for o in brief["options"] if o["id"] == out["recommendation_option_id"])
            out["recommendation_option_id"] = rng.choice([out["recommendation_option_id"].replace("option_", "Option_"), label.split(" ")[0].lower() + "_" + label.split(" ")[1].lower()])
            injected.append("bad_recommendation")
        if hit(faults.overlong):
            if out["constraints"]:
                out["constraints"][0]["reason"] = prose(rng, 640)
            else:
                out["assumptions"].append(prose(rng, 640))
            injected.append("overlong")
        if hit(faults.extra_field):
            out["confidence"] = "medium"
            injected.append("extra_field")
        if hit(faults.missing_field):
            out.pop("dissent", None)
            injected.append("missing_field")
        if out["constraints"] and hit(faults.duplicate_pair):
            out["constraints"].append(copy.deepcopy(out["constraints"][0]))
            injected.append("duplicate_pair")
        if out.get("claims") and hit(faults.duplicate_alias):
            out["claims"].append(copy.deepcopy(out["claims"][0]))
            injected.append("duplicate_alias")
        if hit(faults.prose_wrap):
            injected.append("prose_wrap")
        elif hit(faults.code_fence):
            injected.append("code_fence")
        if stage == "audit" and hit(faults.audit_null):
            out["audit_passed"] = None
            injected.append("audit_null")
        return injected


def footprint_of(out):
    try:
        return contribution_footprint(out)
    except (TypeError, ValueError):
        return None


def fit(out):
    """Oracle conciseness: drop content in priority order until the footprint fits."""
    before = {"constraints": len(out["constraints"]), "responses": len(out["objection_responses"]), "defects": len(out["critical_defects"]), "objections": len(out["objections"])}
    _fit(out)
    names = {"constraints": "constraints", "responses": "objection_responses", "defects": "critical_defects", "objections": "objections"}
    result = {key: before[key] - len(out[names[key]]) for key in before}
    result.update({f"{key}_before": before[key] for key in before})
    return result


def _limit():
    return base.MAX_CONTRIBUTION_FOOTPRINT


def _fit(out):
    steps = [
        lambda: out["claims"].clear(),
        lambda: out["dissent"].clear(),
        lambda: out.__setitem__("assumptions", out["assumptions"][:1]),
        lambda: [c.__setitem__("reason", c["reason"][:70].rstrip() + ".") for c in out["constraints"]],
        lambda: out.__setitem__("summary", out["summary"][:220].rstrip() + "."),
        lambda: [r.__setitem__("response", r["response"][:90].rstrip() + ".") for r in out["objection_responses"]],
        lambda: out["objections"].clear(),
        lambda: out.__setitem__("critical_defects", out["critical_defects"][:1]),
    ]
    for action in steps:
        if footprint_of(out) <= _limit():
            return
        action()
    # then drop non-cost constraints, then any constraint, then responses (last resort)
    while footprint_of(out) > _limit() and out["constraints"]:
        manual = [c for c in out["constraints"] if not c["basis_refs"] or not c["basis_refs"][0].startswith("calc_")]
        (out["constraints"].remove(manual[-1]) if manual else out["constraints"].pop())
    out["reference_ids"] = sorted({ref for c in out["constraints"] for ref in c["basis_refs"]} | set(out["reference_ids"][:2]))[:40]
    while footprint_of(out) > _limit() and out["objection_responses"]:
        out["objection_responses"].pop()
    while footprint_of(out) > _limit() and out["critical_defects"]:
        out["critical_defects"].pop()


def _rid(rng, prefix):
    return prefix + "".join(rng.choice("0123456789abcdef") for _ in range(24))


def completion(provider, text, *, finish, input_bytes, output_tokens, reasoning, rng, cached_p=0.0):
    input_tokens = max(1, input_bytes // 4)
    if provider == "openai":
        cached = (input_tokens // 2) if rng.random() < cached_p else 0
        items = [{"id": _rid(rng, "rs_"), "type": "reasoning", "summary": []}] if reasoning else []
        if text:
            items.append({"id": _rid(rng, "msg_"), "type": "message", "status": "completed" if finish == "stop" else "incomplete", "role": "assistant",
                          "content": [{"type": "output_text", "text": text, "annotations": [], "logprobs": []}]})
        body = {"id": _rid(rng, "resp_"), "object": "response", "status": "completed" if finish == "stop" else "incomplete",
                "incomplete_details": None if finish == "stop" else {"reason": "max_output_tokens"}, "model": "gpt-sim-1-2026-11-01",
                "output": items, "usage": {"input_tokens": input_tokens, "input_tokens_details": {"cached_tokens": cached},
                                            "output_tokens": output_tokens, "output_tokens_details": {"reasoning_tokens": reasoning}, "total_tokens": input_tokens + output_tokens}}
        return httpx.Response(200, headers={"x-request-id": _rid(rng, "req_")}, json=body)
    if provider == "anthropic":
        content = [{"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}] if reasoning else []
        if text:
            content.append({"type": "text", "text": text})
        body = {"id": _rid(rng, "msg_"), "type": "message", "role": "assistant", "model": "claude-sim-1", "content": content,
                "stop_reason": "end_turn" if finish == "stop" else "max_tokens", "stop_sequence": None, "stop_details": None,
                "usage": {"input_tokens": input_tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                          "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0}, "output_tokens": output_tokens, "service_tier": "standard"}}
        return httpx.Response(200, headers={"request-id": _rid(rng, "req_")}, json=body)
    parts = [{"text": text, "thoughtSignature": "c2ln"}] if text else []
    candidate = {"content": {"role": "model", **({"parts": parts} if parts else {})}, "finishReason": "STOP" if finish == "stop" else "MAX_TOKENS", "index": 0}
    usage = {"promptTokenCount": input_tokens, "candidatesTokenCount": max(0, output_tokens - reasoning), "totalTokenCount": input_tokens + output_tokens}
    if reasoning:
        usage["thoughtsTokenCount"] = reasoning
    body = {"candidates": [candidate], "usageMetadata": usage, "modelVersion": "gemini-sim-1", "responseId": _rid(rng, "")}
    return httpx.Response(200, json=body)


def refusal(provider):
    if provider == "openai":
        return httpx.Response(200, json={"id": "resp_refusal", "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "I can't help with that."}]}], "usage": {"input_tokens": 3000, "output_tokens": 12}})
    if provider == "anthropic":
        return httpx.Response(200, json={"id": "msg_refusal", "type": "message", "content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": None, "explanation": None}, "usage": {"input_tokens": 3000, "output_tokens": 0}})
    return httpx.Response(200, json={"candidates": [{"content": {"role": "model"}, "finishReason": "SAFETY", "index": 0}], "usageMetadata": {"promptTokenCount": 3000, "totalTokenCount": 3000}})


def rate_limited(provider):
    if provider == "openai":
        return httpx.Response(429, headers={"retry-after": "20", "x-ratelimit-reset-requests": "20s"}, json={"error": {"message": "Rate limit reached", "type": "requests", "code": "rate_limit_exceeded"}})
    if provider == "anthropic":
        return httpx.Response(429, headers={"retry-after": "15", "request-id": "req_rl"}, json={"type": "error", "error": {"type": "rate_limit_error", "message": "Rate limited"}})
    return httpx.Response(429, json={"error": {"code": 429, "message": "Resource has been exhausted (e.g. check quota).", "status": "RESOURCE_EXHAUSTED",
                                               "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}})


def server_error(provider):
    if provider == "anthropic":
        return httpx.Response(529, headers={"request-id": "req_ol"}, json={"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    if provider == "google":
        return httpx.Response(503, json={"error": {"code": 503, "message": "The model is overloaded. Please try again later.", "status": "UNAVAILABLE"}})
    return httpx.Response(500, json={"error": {"message": "The server had an error while processing your request.", "type": "server_error"}})


def registry_for(model: FakeModel, cfg):
    model.real_model_policy = configured_context_policy(cfg)
    model.advisory_policy = configured_advisory_policy(cfg)
    return {p: HTTPProvider(p, cfg, transport=httpx.MockTransport(model.handler(p)), api_key="synthetic-key") for p in PROVIDERS}
