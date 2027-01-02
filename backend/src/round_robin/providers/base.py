from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
from typing import Literal

from pydantic import ConfigDict, Field

from round_robin.schemas.common import Contract, Id, ShortText
from round_robin.schemas.contributions import Claim, DiscussionObjection, ObjectionResponse


PROVIDERS = ("openai", "anthropic", "google")

# Per-stage request limits (prompt-context-engineering-1, the audit's fix #7; docs/adr/0007). Current OpenAI, Anthropic
# and Gemini models reason by default, and that reasoning counts against the same output cap as the answer, so each
# stage's cap holds its visible answer budget plus a reasoning allowance for its effort. Preflight freezes the resolved
# table into each run ("stage_requests"); these are its defaults, bound into the request contract hash.
#: The effort levels a stage may use, lowest first. Every current flagship accepts these three: OpenAI reasoning.effort,
#: Anthropic output_config.effort, and Gemini thinkingConfig.thinkingLevel (sent as LOW, MEDIUM, HIGH).
REASONING_EFFORTS = ("low", "medium", "high")
#: Initial priors for the reasoning tokens each effort may spend, recalibrated from telemetry later (IMPROVEMENT_PLAN 4.3).
REASONING_TOKENS = {"low": 4_096, "medium": 12_288, "high": 24_576}
#: The largest cap any request carries, including a raised cap after a truncation. Requests are not streamed, so a
#: larger cap could not finish within the longest stage timeout (Anthropic's SDKs require streaming above 21,333).
MAX_OUTPUT_TOKENS_CEILING = 24_576


@dataclass(frozen=True)
class StageRequest:
    effort: str
    answer_tokens: int
    timeout_seconds: float


#: Each stage's default effort, visible answer budget and request timeout ceiling. The timeouts replace the former fixed
#: 90 seconds; the deadline each call gets is still clipped by the run's active time and the task's own time
#: (worker/tasks.py build_request), and the model-call task's Celery limits are derived from the largest (worker/app.py).
STAGE_REQUESTS = {
    "intake": StageRequest("low", 2_048, 120.0),
    "proposal": StageRequest("medium", 4_096, 240.0),
    "critique": StageRequest("medium", 2_048, 240.0),
    "evidence_review": StageRequest("low", 2_048, 150.0),
    "revision": StageRequest("medium", 2_048, 240.0),
    "synthesis": StageRequest("medium", 4_096, 240.0),
    "audit": StageRequest("medium", 4_096, 240.0),
}
MAX_STAGE_TIMEOUT_SECONDS = max(item.timeout_seconds for item in STAGE_REQUESTS.values())


def output_cap(stage: str, effort: str) -> int:
    """The cap a stage's request carries at an effort: its answer budget plus that effort's reasoning allowance."""
    return min(MAX_OUTPUT_TOKENS_CEILING, STAGE_REQUESTS[stage].answer_tokens + REASONING_TOKENS[effort])


#: The default cap of each stage, at its default effort.
OUTPUT_TOKENS = {stage: output_cap(stage, item.effort) for stage, item in STAGE_REQUESTS.items()}
#: The limits a run frozen before per-stage request limits existed keeps until it ends (worker/tasks.py request_limits):
#: the former caps and the former 90-second request bound.
LEGACY_OUTPUT_TOKENS = {"intake": 2048, "proposal": 3072, "critique": 1536, "evidence_review": 2048, "revision": 2048, "synthesis": 4096, "audit": 2048}
LEGACY_TIMEOUT_SECONDS = 90.0


#: The truncation ladder (orchestration/policies.py truncation_rung; IMPROVEMENT_PLAN 4.3): a truncated answer is never sent
#: again unchanged. If reasoning took at least 60% of the output, the retry lowers the effort one accepted level;
#: otherwise it raises the cap by half, up to the ceiling and the operator's billable bound; if it can do neither, it
#: tries the role's fallback provider, and failing that it makes no second call.
TRUNCATION_LADDER = {"version": "truncation-ladder-v1", "lower_effort_when_reasoning_share_at_least": 0.6, "cap_growth": 1.5,
                     "order": ["lower_effort", "raise_cap", "fallback_provider", "no_second_call"], "identical_body_resent": False}


def default_effort(stage: str) -> str:
    return STAGE_REQUESTS[stage].effort if stage in STAGE_REQUESTS else "medium"


def stage_requests(stage_efforts: dict | None = None) -> dict:
    """The per-stage request limits preflight freezes into a run: each stage's effort, cap and timeout ceiling.

    ``stage_efforts`` are the operator's per-stage efforts (ProviderConfiguration.stage_efforts); a stage it does not
    name keeps its default effort, and its cap follows the effort.
    """
    efforts = {**{stage: item.effort for stage, item in STAGE_REQUESTS.items()}, **(stage_efforts or {})}
    return {"version": "stage-requests-v1",
            "stages": {stage: {"effort": efforts[stage], "max_output_tokens": output_cap(stage, efforts[stage]), "timeout_seconds": item.timeout_seconds}
                       for stage, item in STAGE_REQUESTS.items()}}


MAX_PACKET_BYTES = 128_000
MAX_INITIAL_PACKET_BYTES = 48_000
MAX_CONTRIBUTION_FOOTPRINT = 8_000
# ROUND_ROBIN_REAL_MODEL_V0 (IMPROVEMENT_PLAN 4.1, fix #9, class a2): a run frozen with the flag measures the
# contribution footprint instead of enforcing it, and uses these packet byte ceilings, so natural peer answers and
# a full 24-passage selection fit. The adapter's conservative bound still refuses, before sending, any request
# that does not fit the configured model's context window. The 24-passage and 2,000-character limits stay: every
# legacy run's stored evidence, report and views are built on them. A council meeting has neither these ceilings nor
# these limits (docs/adr/0032). Deleted with the flag when the Council replaces this engine.
REAL_MODEL_V0_PACKET_BYTES = 400_000
REAL_MODEL_V0_INITIAL_PACKET_BYTES = 200_000


@dataclass(frozen=True)
class PacketCeilings:
    packet_bytes: int
    initial_packet_bytes: int


def packet_ceilings(real_model_v0: bool = False) -> PacketCeilings:
    """The packet byte ceilings for a run with or without ROUND_ROBIN_REAL_MODEL_V0, read from the constants above when called."""
    if real_model_v0:
        return PacketCeilings(REAL_MODEL_V0_PACKET_BYTES, REAL_MODEL_V0_INITIAL_PACKET_BYTES)
    return PacketCeilings(MAX_PACKET_BYTES, MAX_INITIAL_PACKET_BYTES)


def contribution_footprint(output: dict) -> int:
    """Conservative v2 space for raw content, IDs, claims and issue provenance.

    Seven substantive contributions fit the standard path, including correction.
    The multiplier covers simultaneous peer/claim/obligation representations;
    metadata allowances cover server-issued identities and timestamps.
    """
    raw = len(json.dumps(output, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
    openings = sum(len(output.get(key, [])) for key in ("objections", "critical_defects", "dissent"))
    return raw * 3 + 640 * (len(output.get("claims", [])) + openings + len(output.get("objection_responses", [])))


class OutputConstraint(Contract):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    option_id: Id
    requirement_id: Id
    result: Literal["pass", "fail", "unknown", "not_applicable"]
    reason: str = Field(min_length=1, max_length=500)
    basis_refs: list[Id] = Field(max_length=40)


class IntakeChange(Contract):
    field: Literal["goal", "question", "horizon_months", "hard_requirements", "options"]
    proposed_value_json: str = Field(min_length=1, max_length=4000)
    reason: ShortText
    reference_ids: list[Id] = Field(default_factory=list, max_length=12)


class ProviderOutput(Contract):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    summary: str = Field(min_length=1, max_length=4000)
    recommendation_option_id: Id | None
    reference_ids: list[Id] = Field(max_length=40)
    questions: list[ShortText] = Field(max_length=3)
    assumptions: list[ShortText] = Field(max_length=20)
    constraints: list[OutputConstraint] = Field(max_length=100)
    audit_passed: bool | None
    critical_defects: list[ShortText] = Field(max_length=12)
    dissent: list[ShortText] = Field(max_length=12)
    claims: list[Claim] = Field(default_factory=list, max_length=20)
    proposed_changes: list[IntakeChange] = Field(default_factory=list, max_length=5)
    objections: list[DiscussionObjection] = Field(default_factory=list, max_length=12)
    objection_responses: list[ObjectionResponse] = Field(default_factory=list, max_length=40)


@dataclass(frozen=True)
class ProviderRequest:
    run_id: str
    step_id: str
    stage: str
    role_slot: str
    brief: dict
    evidence: list[dict]
    peer_outputs: list[dict]
    allowed_reference_ids: frozenset[str]
    max_output_tokens: int
    timeout_seconds: float
    repair: bool = False
    calculations: tuple[dict, ...] = ()
    claims: tuple[dict, ...] = ()
    cost_as_of: str | None = None
    repair_diagnostics: tuple[dict, ...] = ()
    open_objections: tuple[dict, ...] = ()
    assessments: tuple[dict, ...] = ()
    # The run's frozen ROUND_ROBIN_REAL_MODEL_V0 value (worker/tasks.py build_request); never sent to the model.
    real_model_v0: bool = False
    # The reasoning effort the adapter sends with this request (REASONING_EFFORTS); None means the stage's default effort.
    # A request setting, like the cap and the timeout: it is never part of the packet the model reads.
    reasoning_effort: str | None = None

    def packet(self) -> dict:
        if self.stage == "proposal" and self.peer_outputs:
            raise ProviderFailure("independence_violation", retryable=False, may_have_sent=False)
        claim_ids = {item["id"] for item in self.claims}
        peer_packets = []
        for peer in self.peer_outputs:
            value = {**peer, "output": dict(peer["output"])}
            if all(item.get("id") in claim_ids for item in value["output"].get("claims", [])):
                value["output"].pop("claims", None)
            peer_packets.append(value)
        # The full ledger is saved separately. Deliver current obligations and
        # the last answer needed for independent review without replaying all
        # prior opening/response text in every packet.
        obligations = []
        for issue in self.open_objections:
            value = {key: item for key, item in issue.items() if key != "events"}
            answers = [item for item in issue.get("events", []) if item.get("disposition") == "answered"]
            if answers:
                value["latest_answer"] = answers[-1]
            obligations.append(value)
        result = {
            "stage": self.stage, "role": self.role_slot, "brief": self.brief,
            "evidence": self.evidence, "peer_outputs": peer_packets,
            "allowed_reference_ids": sorted(self.allowed_reference_ids),
            "calculations": list(self.calculations),
            "claims": list(self.claims),
            "cost_as_of": self.cost_as_of,
            "repair": self.repair,
            "repair_diagnostics": list(self.repair_diagnostics),
            "open_objections": obligations,
            "assessments": list(self.assessments),
        }
        try:
            raw = json.dumps(result, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError) as exc:
            raise ProviderFailure("invalid_packet", retryable=False, may_have_sent=False) from exc
        ceilings = packet_ceilings(self.real_model_v0)
        if len(raw.encode()) > ceilings.packet_bytes or len(self.evidence) > 24 or any(len(str(e.get("text", ""))) > 2000 for e in self.evidence):
            raise ProviderFailure("context_limit", retryable=False, may_have_sent=False)
        if self.stage in {"intake", "proposal"} and len(raw.encode()) > ceilings.initial_packet_bytes:
            raise ProviderFailure("context_limit", retryable=False, may_have_sent=False)
        token_ceiling = MAX_OUTPUT_TOKENS_CEILING if self.stage in STAGE_REQUESTS else 4096
        timeout_ceiling = STAGE_REQUESTS[self.stage].timeout_seconds if self.stage in STAGE_REQUESTS else LEGACY_TIMEOUT_SECONDS
        if (type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens <= token_ceiling
                or not 0 < self.timeout_seconds <= timeout_ceiling
                or self.reasoning_effort is not None and self.reasoning_effort not in REASONING_EFFORTS):
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False)
        return result


@dataclass(frozen=True)
class ProviderResult:
    output: ProviderOutput
    cost_usd: Decimal | None
    usage: dict
    simulated: bool
    actual_provider: str
    actual_model: str
    provider_request_id: str | None = None
    raw_text: str | None = None


class ProviderFailure(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False, may_have_sent: bool = True, retry_after: float | None = None, cost_usd: Decimal | None = None, provider_request_id: str | None = None, raw_text: str | None = None, diagnostics: tuple[dict, ...] = (), truncation: dict | None = None, stop_reason: str | None = None, not_billed: bool = False, retry_declined: bool = False, vendor_message: str | None = None):
        # Exception text is deliberately content/credential free.
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.may_have_sent = may_have_sent
        # The vendor answered with a well-formed error that its published billing rules do not charge (providers/http.py
        # NOT_BILLED_ERRORS): the attempt settles at zero as not billed rather than as unknown exposure (budget-admission-1).
        self.not_billed = not_billed
        # The vendor said not to retry a failure that is otherwise retried (x-should-retry: false;
        # providers/error_classifier.py): it is not sent to this provider again, and a moderator role moves to its
        # fallback provider at once (orchestration/policies.py plan_recovery; real-llm-robustness-10).
        self.retry_declined = retry_declined
        self.retry_after = retry_after
        self.cost_usd = cost_usd
        self.provider_request_id = provider_request_id
        self.raw_text = raw_text
        self.diagnostics = diagnostics
        # For a truncated answer: the vendor's stop reason, the output and reasoning tokens it reported, and the cap,
        # effort and cap limit the request was sent with (providers/http.py), which the truncation ladder reads.
        self.truncation = truncation
        # For any other answer the vendor stopped (a refusal, a context-window or account stop, or provider_stop): its own
        # stop reason as a plain identifier (providers/http.py STOP_REASONS), recorded with the attempt.
        self.stop_reason = stop_reason
        # For provider_schema_rejected, the vendor's refusal of the output schema: its own message, one line of at most
        # 300 printable characters (providers/error_classifier.py schema_rejection), recorded with the attempt so the
        # operator can see which keyword or limit it named (gap-vendor-schema-1 and -2).
        self.vendor_message = vendor_message


def validate_output(output: ProviderOutput, request: ProviderRequest) -> ProviderOutput:
    # Under ROUND_ROBIN_REAL_MODEL_V0 the footprint is a measurement (recorded with the committed contribution in
    # worker/tasks.py), never a reason to reject a paid, valid answer (real-llm-robustness-1).
    if not request.real_model_v0 and contribution_footprint(output.model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT:
        raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({"code": "contribution_context_envelope", "path": "$", "instruction": "Return a concise complete response within the 8,000-byte downstream footprint. Preserve material objections; split no required premise or concern silently."},))
    if request.stage == "intake" and (output.claims or output.objections or output.objection_responses):
        raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({"code": "unconfirmed_intake_content", "path": "claims/objections/objection_responses", "instruction": "Use questions and proposed_changes during intake; do not commit claims or objections until the brief is confirmed."},))
    allowed_options = {o["id"] for o in request.brief.get("options", [])}
    allowed_requirements = {r["id"] for r in request.brief.get("hard_requirements", [])}
    references = set(output.reference_ids)
    if len({change.field for change in output.proposed_changes}) != len(output.proposed_changes):
        raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({"code": "duplicate_intake_field", "path": "proposed_changes"},))
    for change in output.proposed_changes:
        if request.stage != "intake":
            raise ProviderFailure("unexpected_brief_change", retryable=False)
        try:
            value = json.loads(change.proposed_value_json)
            from round_robin.schemas.briefs import DraftBrief
            DraftBrief.model_validate({**request.brief, change.field: value})
        except (ValueError, TypeError):
            raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({"code": "invalid_intake_change", "path": f"proposed_changes.{change.field}"},)) from None
        references.update(change.reference_ids)
    aliases = {claim.alias for claim in output.claims}
    if len(aliases) != len(output.claims):
        raise ProviderFailure("schema_invalid", retryable=True)
    prior_claim_ids = {claim["id"] for claim in request.claims}
    for claim in output.claims:
        if claim.predecessor_id is not None and claim.predecessor_id not in prior_claim_ids:
            raise ProviderFailure("invalid_reference", retryable=True)
        references.update(claim.reference_ids)
        references.update(claim.refuting_reference_ids)
        for basis in claim.support_bases:
            references.update(basis.reference_ids)
    if len({item.alias for item in output.objections}) != len(output.objections):
        raise ProviderFailure("schema_invalid", retryable=True)
    for objection in output.objections:
        if (objection.option_id is not None and objection.option_id not in allowed_options
                or objection.requirement_id is not None and objection.requirement_id not in allowed_requirements):
            raise ProviderFailure("invalid_reference", retryable=True)
        references.update(objection.reference_ids)
        if objection.target_reference_id is not None:
            references.add(objection.target_reference_id)
    open_ids = {item["id"] for item in request.open_objections}
    response_ids = [item.objection_id for item in output.objection_responses]
    if len(response_ids) != len(set(response_ids)) or not set(response_ids) <= open_ids:
        raise ProviderFailure("invalid_reference", retryable=True)
    for response in output.objection_responses:
        references.update(response.reference_ids)
    if len({(result.option_id, result.requirement_id) for result in output.constraints}) != len(output.constraints):
        raise ProviderFailure("schema_invalid", retryable=True)
    for result in output.constraints:
        if result.option_id not in allowed_options or result.requirement_id not in allowed_requirements:
            raise ProviderFailure("invalid_reference", retryable=True)
        references.update(result.basis_refs)
    if len(references) > 40:
        raise ProviderFailure("schema_invalid", retryable=True)
    if not references <= request.allowed_reference_ids | aliases or output.recommendation_option_id is not None and output.recommendation_option_id not in allowed_options:
        raise ProviderFailure("invalid_reference", retryable=True, diagnostics=({"code": "invalid_reference", "path": "reference_ids/constraints/claims", "instruction": "Use only allowed_reference_ids or declared new claim aliases."},))
    from round_robin.research.claims import ClaimRejected, grounded_claim_aliases
    try:
        grounded = grounded_claim_aliases(
            [claim.model_dump(mode="json") for claim in output.claims],
            support_reference_ids={item["id"] for item in request.evidence} | {item["id"] for item in request.calculations if item.get("output") is not None},
            prior_claims=request.claims,
            reference_statuses={item["id"]: item.get("verification_status", "not_checked") for item in request.evidence},
        )
    except ClaimRejected as exc:
        raise ProviderFailure("invalid_reference", retryable=True) from exc
    for claim in output.claims:
        if claim.kind in {"fact", "calculation"} and claim.evidence_status == "supported" and claim.alias not in grounded:
            claim.evidence_status = "not_checked"
    if request.stage != "intake" and output.questions:
        raise ProviderFailure("unexpected_clarification", retryable=False)
    if request.stage in {"proposal", "synthesis"} and not output.constraints and not output.reference_ids and output.recommendation_option_id is None:
        raise ProviderFailure("substantive_content_unavailable", retryable=False)
    if request.stage == "audit" and output.audit_passed is None:
        # A content defect like any schema rejection: the retry is a repair that names the missing field, never the same
        # request sent again (worker/tasks.py REPAIR_CODES).
        raise ProviderFailure("missing_audit_result", retryable=True, diagnostics=({"code": "missing_audit_result", "path": "audit_passed", "instruction": "Set audit_passed to true or false."},))
    return output
