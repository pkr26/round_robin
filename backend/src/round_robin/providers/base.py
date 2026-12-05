from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
import json
import math
import re
from typing import Literal

from pydantic import ConfigDict, Field

from round_robin.schemas.common import Contract, Id, ShortText
from round_robin.schemas.contributions import Claim, DiscussionObjection, ObjectionResponse
from round_robin.errors import RoundRobinError
from .inference import FINAL_REQUEST_SECONDS, FINAL_STAGES, ORDINARY_REQUEST_SECONDS, OUTPUT_TOKENS, request_output_ceiling
from .context import packet_byte_limits, real_model_enabled
from .advisory import advisory_enabled


PROVIDERS = ("openai", "anthropic", "google")
MAX_PACKET_BYTES = 128_000
MAX_INITIAL_PACKET_BYTES = 48_000
MAX_CONTRIBUTION_FOOTPRINT = 8_000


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
    reasoning_effort: Literal["low", "medium"] | None = None
    stream: bool = False
    truncation_retry: bool = False
    deadline_monotonic: float | None = field(default=None, repr=False, compare=False)
    send_window_open: Callable[[], bool] | None = field(default=None, repr=False, compare=False)
    real_model_policy: str | None = None
    advisory_policy: str | None = None

    def packet(self) -> dict:
        try:
            max_packet_bytes, max_initial_packet_bytes = packet_byte_limits(self.real_model_policy)
            if advisory_enabled(self.advisory_policy) and not real_model_enabled(self.real_model_policy):
                raise ValueError("Advisory policy requires its context policy")
        except ValueError:
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False) from None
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
        if len(raw.encode()) > max_packet_bytes or len(self.evidence) > 24 or any(len(str(e.get("text", ""))) > 2000 for e in self.evidence):
            raise ProviderFailure("context_limit", retryable=False, may_have_sent=False)
        if self.stage in {"intake", "proposal"} and len(raw.encode()) > max_initial_packet_bytes:
            raise ProviderFailure("context_limit", retryable=False, may_have_sent=False)
        if self.reasoning_effort not in (None, "low", "medium") or (
            self.stream and (self.stage not in FINAL_STAGES or self.reasoning_effort is None)
        ):
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False)
        ceiling = request_output_ceiling(self.stage, reasoning_effort=self.reasoning_effort,
                                         truncation_retry=self.truncation_retry)
        timeout = FINAL_REQUEST_SECONDS if self.stream else ORDINARY_REQUEST_SECONDS
        if not 1 <= self.max_output_tokens <= ceiling or not 0 < self.timeout_seconds <= timeout:
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False)
        if self.deadline_monotonic is not None and (
            type(self.deadline_monotonic) not in (int, float) or not -math.inf < self.deadline_monotonic < math.inf
        ):
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False)
        if self.send_window_open is not None and not callable(self.send_window_open):
            raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False)
        return result


@dataclass(frozen=True)
class ProviderResult:
    output: ProviderOutput
    cost_usd: Decimal | None
    usage: dict
    simulated: bool
    actual_provider: str
    actual_model: str | None
    provider_request_id: str | None = None
    raw_text: str | None = None
    advisories: tuple[dict, ...] = ()
    requested_model: str | None = None
    reported_model: str | None = None
    reasoning_tokens: int | None = None
    provider_response_id: str | None = None
    provider_request_id_source: str | None = None


class ProviderFailure(RoundRobinError, RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False, may_have_sent: bool = True,
                 retry_after: float | None = None, cost_usd: Decimal | None = None,
                 provider_request_id: str | None = None, raw_text: str | None = None,
                 diagnostics: tuple[dict, ...] = (), usage: dict | None = None,
                 token_limit: bool = False, incomplete_reason: str | None = None,
                 requested_model: str | None = None, reported_model: str | None = None,
                 reasoning_tokens: int | None = None, provider_response_id: str | None = None,
                 provider_request_id_source: str | None = None):
        # Exception text is deliberately content/credential free.
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.may_have_sent = may_have_sent
        self.retry_after = retry_after
        self.cost_usd = cost_usd
        self.provider_request_id = provider_request_id
        self.raw_text = raw_text
        self.diagnostics = diagnostics
        self.usage = usage or {}
        self.token_limit = token_limit
        self.incomplete_reason = incomplete_reason
        self.requested_model = requested_model
        self.reported_model = reported_model
        self.reasoning_tokens = reasoning_tokens
        self.provider_response_id = provider_response_id
        self.provider_request_id_source = provider_request_id_source


def _receipt_identifier(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,256}", value) else None


def receipt_provenance(value, *, requested_model=None) -> dict:
    """Bound saved receipt metadata without inferring a served model from an alias.

    Legacy adapters and saved rows have no provenance fields. A caller may supply
    the authorized request model, but that never establishes a reported model.
    The historical request-ID field also accepts response IDs; its source keeps
    that receipt compatibility explicit.
    """
    def read(key):
        return value.get(key) if isinstance(value, dict) else getattr(value, key, None)

    fields = ("requested_model", "reported_model", "reasoning_tokens", "provider_response_id",
              "provider_request_id_source")
    if requested_model is None and all(read(key) is None for key in fields):
        return {}
    reasoning = read("reasoning_tokens")
    source = read("provider_request_id_source")
    return {
        "requested_model": _receipt_identifier(read("requested_model")) or _receipt_identifier(requested_model),
        "reported_model": _receipt_identifier(read("reported_model")),
        "reasoning_tokens": reasoning if type(reasoning) is int and 0 <= reasoning <= 2 ** 63 - 1 else None,
        "provider_request_id": _receipt_identifier(read("provider_request_id")),
        "provider_response_id": _receipt_identifier(read("provider_response_id")),
        "provider_request_id_source": source if isinstance(source, str) and source in {
            "x-request-id", "request-id", "response.id", "response.responseId",
        } else None,
    }


def normalize_advisories(output: ProviderOutput, request: ProviderRequest) -> tuple[ProviderOutput, tuple[dict, ...]]:
    """Retain unconfirmed advice separately from the accepted contribution."""
    try:
        enabled = advisory_enabled(request.advisory_policy)
        if enabled and not real_model_enabled(request.real_model_policy):
            raise ValueError("Advisory policy requires its context policy")
    except ValueError:
        raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False) from None
    if not enabled:
        return output, ()
    normalized = output.model_copy(deep=True)
    retained = []
    if request.stage != "intake":
        retained.extend({"code": "stray_question", "question": question} for question in output.questions)
        retained.extend({"code": "stray_brief_change", "change": change.model_dump(mode="json")}
                        for change in output.proposed_changes)
        normalized.questions, normalized.proposed_changes = [], []
    else:
        from round_robin.schemas.briefs import DraftBrief
        counts = Counter(change.field for change in output.proposed_changes)
        valid = []
        for change in normalized.proposed_changes:
            code = "duplicate_intake_field" if counts[change.field] > 1 else None
            if code is None:
                try:
                    value = json.loads(change.proposed_value_json)
                    DraftBrief.model_validate({**request.brief, change.field: value})
                except (ValueError, TypeError):
                    code = "invalid_intake_change"
            if code:
                retained.append({"code": code, "change": change.model_dump(mode="json")})
            else:
                valid.append(change)
        normalized.proposed_changes = valid
    return normalized, tuple(retained)


def validate_output(output: ProviderOutput, request: ProviderRequest) -> ProviderOutput:
    output, _ = normalize_advisories(output, request)
    try:
        real_model = real_model_enabled(request.real_model_policy)
    except ValueError:
        raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False) from None
    if not real_model and contribution_footprint(output.model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT:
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
        raise ProviderFailure("missing_audit_result", retryable=True)
    return output
