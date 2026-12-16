"""Nonsecret, explicitly funded operator configuration; never inferred from keys."""
from datetime import date
from decimal import Decimal
from typing import Literal, Self

from pydantic import AwareDatetime, Field, ValidationInfo, model_serializer, model_validator

from .common import Contract, Hash, Money, Rate, ShortText
from .contributions import Provider
from .preflight import FinishPolicy, Limits


def _without_unset(data: dict, *names: str) -> dict:
    """Leave an optional field out of the canonical dump while it is unset, so that a file which does not use it keeps the
    hash a run froze before the field existed (operator_configuration_hash, orchestration/configuration.py)."""
    for name in names:
        if data.get(name) is None:
            data.pop(name, None)
    return data


class Pricing(Contract):
    version: ShortText
    input_usd_per_million: Rate
    output_usd_per_million: Rate
    billable_output_bound_tokens: int = Field(ge=4096, le=200000, strict=True)
    reasoning_exposure_bounded: Literal[True]
    effective_date: date


#: A reasoning effort level; providers/base.py REASONING_EFFORTS lists them, lowest first.
Effort = Literal["low", "medium", "high"]
#: The stages whose requests take a per-stage effort (providers/base.py STAGE_REQUESTS).
StageName = Literal["intake", "proposal", "critique", "evidence_review", "revision", "synthesis", "audit"]


class SchemaAcceptance(Contract):
    """A recorded conformance probe (IMPROVEMENT_PLAN 4.10, A0b.5): OpenAI accepted the strict output schema with the
    length keywords minLength and maxLength for exactly this model.

    A run frozen with ROUND_ROBIN_REAL_MODEL_V0 sends those keywords to OpenAI only while ``model`` is the pinned model
    and ``schema_sha256`` is the digest of the very schema they would be sent in (providers/structured.py schema_profile;
    the ``openai-length-keywords`` schema of providers/http.py flagged_wire_schemas). Otherwise they move into the field
    descriptions, and ProviderOutput still enforces them (gap-vendor-schema-2; docs/adr/0021).
    """

    model: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:/-]{1,128}$")
    keywords: list[Literal["minLength", "maxLength"]] = Field(min_length=2, max_length=2)
    schema_sha256: Hash
    verified_at: AwareDatetime
    evidence_version: ShortText

    @model_validator(mode="after")
    def both_length_keywords(self) -> Self:
        if set(self.keywords) != {"minLength", "maxLength"}:
            raise ValueError("Record the probe's acceptance of both minLength and maxLength")
        return self


class Capabilities(Contract):
    structured_text: Literal[True]
    context_window_tokens: int = Field(ge=8192, le=2000000, strict=True)
    verified_at: AwareDatetime
    evidence_version: ShortText
    # The reasoning efforts the pinned model accepts through its vendor's control (OpenAI reasoning.effort, Anthropic
    # output_config.effort with adaptive thinking, Gemini thinkingConfig.thinkingLevel). Unset means all three, which
    # every current flagship accepts; an empty list declares a model that takes no reasoning control (a non-reasoning
    # OpenAI model, Gemini 2.5, Claude Haiku 4.5), whose requests then carry none.
    reasoning_efforts: list[Effort] | None = Field(default=None, max_length=3)
    # OpenAI only: the recorded conformance probe under which a run frozen with ROUND_ROBIN_REAL_MODEL_V0 sends minLength and
    # maxLength (SchemaAcceptance). Unset, they move into the field descriptions.
    schema_acceptance: SchemaAcceptance | None = None

    @model_validator(mode="after")
    def distinct_efforts(self) -> Self:
        if self.reasoning_efforts is not None and len(set(self.reasoning_efforts)) != len(self.reasoning_efforts):
            raise ValueError("Declare each accepted reasoning effort once")
        return self

    @model_serializer(mode="wrap")
    def canonical(self, handler):
        return _without_unset(handler(self), "reasoning_efforts", "schema_acceptance")

    def accepted_efforts(self) -> list[str]:
        return ["low", "medium", "high"] if self.reasoning_efforts is None else list(self.reasoning_efforts)


class AggregateFunding(Contract):
    deployment_daily_usd: Money
    deployment_monthly_usd: Money
    owner_daily_usd: Money
    owner_monthly_usd: Money
    # The deployment's open-liability cap: the most reserved, unknown and held exposure, across every period, with which a
    # new meeting may still start (orchestration/budget.py; budget-admission-1). Unset means the default of 5 USD.
    deployment_open_liability_usd: Money | None = None

    @model_serializer(mode="wrap")
    def canonical(self, handler):
        return _without_unset(handler(self), "deployment_open_liability_usd")


class ResearchConfiguration(Contract):
    enabled: bool = False
    pricing_version: ShortText | None = None
    per_request_usd: Money | None = None
    approved_public_region: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def funded_price(self) -> Self:
        if self.enabled and (not self.pricing_version or self.per_request_usd is None or Decimal(self.per_request_usd) <= 0):
            raise ValueError("Enabled public research requires versioned conservative request pricing")
        return self


class ProviderConfiguration(Contract):
    schema_version: Literal["1.0"] = "1.0"
    version: ShortText
    funded: Literal[True]
    protocol: Literal["independent_review_provisional"] = "independent_review_provisional"
    prompt_version: ShortText
    models: dict[Provider, str]
    pricing: dict[Provider, Pricing]
    capabilities: dict[Provider, Capabilities]
    limits: Limits
    finish_policy: FinishPolicy
    aggregate_funding: AggregateFunding
    anthropic_api_version: date
    expires_at: AwareDatetime
    fallbacks: dict[Literal["intake", "synthesis", "audit"], list[Provider]]
    research: ResearchConfiguration = Field(default_factory=ResearchConfiguration)
    # Per-stage reasoning effort, frozen with each run (prompt-context-engineering-1). A stage it does not name keeps its
    # default (providers/base.py STAGE_REQUESTS), and its output cap follows the effort.
    stage_efforts: dict[StageName, Effort] | None = None

    @model_serializer(mode="wrap")
    def canonical(self, handler):
        return _without_unset(handler(self), "stage_efforts")

    @model_validator(mode="after")
    def complete_three_provider_scope(self, info: ValidationInfo) -> Self:
        expected = {"openai", "anthropic", "google"}
        if any(set(values) != expected for values in (self.models, self.pricing, self.capabilities)):
            raise ValueError("All three configured providers require pinned models, conservative pricing and verified capabilities")
        import re
        for provider, model in self.models.items():
            if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", model) or provider == "google" and ("/" in model or ":" in model):
                raise ValueError("Provider model identifier is invalid")
        for provider, capability in self.capabilities.items():
            # Only OpenAI's length keywords wait on a recorded probe: Anthropic documents them as refused and Gemini's
            # structured-output guide does not list them, so neither is sent them (docs/adr/0021).
            record = capability.schema_acceptance
            if record is None:
                continue
            if provider != "openai":
                raise ValueError("Only OpenAI records a schema acceptance probe")
            if record.model != self.models[provider]:
                raise ValueError("The recorded schema acceptance probe must name the pinned OpenAI model")
            if record.model.startswith("ft:"):
                raise ValueError("OpenAI documents minLength and maxLength as unsupported for fine-tuned models")
        if set(self.fallbacks) != {"intake", "synthesis", "audit"} or any(not values or len(set(values)) != len(values) for values in self.fallbacks.values()):
            raise ValueError("Declare bounded moderator fallback ordering")
        if Decimal(self.finish_policy.reserved_usd) > Decimal(self.limits.per_run_usd) or self.finish_policy.reserved_requests > self.limits.max_requests or self.finish_policy.reserved_active_seconds > self.limits.active_seconds:
            raise ValueError("Protected finishing resources must fit inside original run limits")
        # The active time must hold intake and the proposals at their full stage timeouts, then the mandatory tail and its
        # margin (orchestration-control-2; docs/adr/0009): a shorter one leaves a slow meeting's proposals short or none.
        # Those of the protocol version a live run pinned, when its frozen file is checked again (validation context
        # ``policy``, orchestration/configuration.py); at preflight, those of the current version, which the new run pins
        # (orchestration-control-8; docs/adr/0013).
        from round_robin.orchestration.protocol import minimum_active_seconds
        least = minimum_active_seconds(self.finish_policy.reserved_active_seconds, policy=(info.context or {}).get("policy"))
        if self.limits.active_seconds < least:
            raise ValueError(f"Active time must hold intake and the proposals at their stage timeouts plus the mandatory finish tail: at least {least:g} seconds")
        if any(Decimal(value) <= 0 for value in self.aggregate_funding.model_dump().values()):
            raise ValueError("Explicit aggregate funding limits must be positive")
        open_liability = self.aggregate_funding.deployment_open_liability_usd
        if open_liability is not None and Decimal(open_liability) < Decimal(self.finish_policy.reserved_usd):
            # Every meeting starts by reserving its finish money, which the open-liability cap counts (budget-admission-1).
            raise ValueError("The open-liability cap must hold at least one meeting's finish reserve")
        from round_robin.providers.base import stage_requests
        efforts = {item["effort"] for item in stage_requests(self.stage_efforts)["stages"].values()}
        for capability in self.capabilities.values():
            accepted = capability.accepted_efforts()
            if accepted and not efforts <= set(accepted):
                raise ValueError("Every stage's reasoning effort must be one the configured model accepts")
        return self
