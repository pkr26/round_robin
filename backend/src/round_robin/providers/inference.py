"""Frozen text inference settings and the single funded truncation retry."""

from dataclasses import dataclass
from typing import Literal


INFERENCE_POLICY = "provider-reasoning-v1"
ORDINARY_REQUEST_SECONDS = 90
FINAL_REQUEST_SECONDS = 150
TASK_SOFT_LIMIT_SECONDS = 175
TASK_HARD_LIMIT_SECONDS = 200
ORDINARY_LEASE_SECONDS = 150
FINAL_LEASE_SECONDS = 225
VISIBILITY_TIMEOUT_SECONDS = 1800
PERSISTENCE_MARGIN_SECONDS = 25

OUTPUT_TOKENS = {"intake": 2048, "proposal": 3072, "critique": 1536, "evidence_review": 2048,
                 "revision": 2048, "synthesis": 4096, "audit": 2048}
REASONING_TOKENS = {"intake": 8192, "proposal": 16384, "critique": 12288, "evidence_review": 12288,
                    "revision": 12288, "synthesis": 16384, "audit": 16384}
FINAL_STAGES = frozenset({"synthesis", "audit"})
LOW_EFFORT_STAGES = frozenset({"intake", "audit"})


ReasoningEffort = Literal["low", "medium"]
GEMINI_4_MODELS = ("gemini-4-carbon", "gemini-4-argon", "gemini-4-neon", "gemini-4-hydrogen")

# Model IDs are exact. Existing operator-pinned models outside this supported
# list keep their original wire format.
MODEL_PROFILES = {
    "openai": dict.fromkeys(("gpt-5", "gpt-5-mini", "gpt-5-mini-2025-08-07", "gpt-5-nano", "gpt-5.4",
                             "gpt-5.5", "gpt-5.5-2026-04-23", "gpt-5.6", "gpt-5.6-sol", "gpt-6-astra",
                             "gpt-6-sol", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"), "openai_effort"),
    "anthropic": {
        **dict.fromkeys(("claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8", "claude-sonnet-4-6"), "claude_adaptive"),
        **dict.fromkeys(("claude-opus-5", "claude-opus-5-5", "claude-sonnet-5", "claude-sonnet-5-5",
                         "claude-haiku-5-5"), "claude_effort"),
    },
    "google": {
        "gemini-2.5-flash-lite": "gemini_budget",
        "gemini-3-pro-preview": "gemini_low_high",
        **dict.fromkeys(("gemini-3-flash-preview", "gemini-3.1-pro-preview", "gemini-3.1-flash-lite",
                         "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", *GEMINI_4_MODELS), "gemini_level"),
    },
}
GEMINI_LEVELS = {"gemini_level": {"low": "LOW", "medium": "MEDIUM"},
                 "gemini_low_high": {"low": "LOW", "medium": "HIGH"}}
GEMINI_BUDGETS = {"low": 1024, "medium": 4096}


@dataclass(frozen=True)
class InferenceSettings:
    max_output_tokens: int
    timeout_seconds: int
    reasoning_effort: ReasoningEffort | None
    stream: bool


def _profile(provider, model):
    return MODEL_PROFILES.get(provider, {}).get(model) if isinstance(model, str) else None


def reasoning_controls(provider, model, effort):
    if effort is None:
        return {}
    profile = _profile(provider, model)
    if effort not in {"low", "medium"} or profile is None:
        raise ValueError("Unsupported reasoning profile")
    if profile == "openai_effort":
        return {"reasoning": {"effort": effort}}
    if profile == "claude_adaptive":
        return {"thinking": {"type": "adaptive", "display": "omitted"}, "output_config": {"effort": effort}}
    if profile == "claude_effort":
        return {"output_config": {"effort": effort}}
    if profile == "gemini_budget":
        return {"thinkingConfig": {"thinkingBudget": GEMINI_BUDGETS[effort]}}
    return {"thinkingConfig": {"thinkingLevel": GEMINI_LEVELS[profile][effort]}}


def supports_inference(configuration):
    return any(_profile(provider, model) for provider, model in configuration.get("models", {}).items())


def inference_enabled(configuration):
    return (configuration.get("mode") == "live" and configuration.get("funded") is True
            and configuration.get("inference_policy") == INFERENCE_POLICY)


def minimum_finish_seconds(configuration):
    return 2 * (FINAL_REQUEST_SECONDS + 5) if inference_enabled(configuration) else 190


def request_output_ceiling(stage, *, reasoning_effort=None, truncation_retry=False):
    caps = REASONING_TOKENS if reasoning_effort is not None else OUTPUT_TOKENS
    cap = caps.get(stage, 4096)
    return cap * 3 // 2 if truncation_retry else cap


def inference_settings(configuration, provider, stage, *, retry=None):
    ordinary = InferenceSettings(OUTPUT_TOKENS.get(stage, 4096), ORDINARY_REQUEST_SECONDS, None, False)
    if not inference_enabled(configuration):
        return ordinary
    supported = bool(_profile(provider, configuration.get("models", {}).get(provider))) and stage in REASONING_TOKENS
    effort = ("low" if stage in LOW_EFFORT_STAGES else "medium") if supported else None
    cap = request_output_ceiling(stage, reasoning_effort=effort)
    billable = configuration.get("pricing", {}).get(provider, {}).get("billable_output_bound_tokens")
    if type(billable) is int and billable > 0:
        cap = min(cap, billable)
    stream = supported and stage in FINAL_STAGES
    timeout = FINAL_REQUEST_SECONDS if stream else ORDINARY_REQUEST_SECONDS
    if retry is None:
        return InferenceSettings(cap, timeout, effort, stream)
    allowed = _retry_options(configuration, provider, stage, cap, effort)
    if retry not in allowed:
        from .base import ProviderFailure

        raise ProviderFailure("invalid_request_limits", may_have_sent=False)
    return InferenceSettings(retry["max_output_tokens"], timeout, retry["reasoning_effort"], stream)


def _retry_options(configuration, provider, stage, cap, effort):
    options = []
    if effort == "medium":
        options.append({"max_output_tokens": cap, "reasoning_effort": "low"})
    billable = configuration.get("pricing", {}).get(provider, {}).get("billable_output_bound_tokens")
    if type(billable) is int:
        raised = min(cap * 3 // 2, billable, request_output_ceiling(stage, reasoning_effort=effort, truncation_retry=True))
        if raised > cap:
            options.append({"max_output_tokens": raised, "reasoning_effort": effort})
    return options


def next_inference_retry(configuration, provider, stage, request, usage):
    if not inference_enabled(configuration) or request.truncation_retry:
        return None
    options = _retry_options(configuration, provider, stage, request.max_output_tokens, request.reasoning_effort)
    hidden, total = usage.get("reasoning_tokens"), usage.get("output_tokens")
    reasoning_dominated = (type(hidden) is int and type(total) is int and 0 < hidden <= total
                           and 5 * hidden >= 3 * total)
    if not options:
        return None
    return options[0] if reasoning_dominated else options[-1]


def inference_policy_descriptor():
    controls = {profile: {level: reasoning_controls(provider, model, level) for level in ("low", "medium")}
                for provider, models in MODEL_PROFILES.items() for model, profile in models.items()}
    return {
        "version": INFERENCE_POLICY, "models": MODEL_PROFILES, "controls": controls,
        "output_tokens": REASONING_TOKENS, "low_effort_stages": sorted(LOW_EFFORT_STAGES),
        "streaming_stages": sorted(FINAL_STAGES), "retry_cap_numerator": 3, "retry_cap_denominator": 2,
        "reasoning_retry_threshold_percent": 60, "output_ceiling": "frozen_billable_output_tokens",
        "gemini_continuation_unsupported_models": GEMINI_4_MODELS,
        "gemini_usage_receipt": "response-bound-monotone-visible-v3",
        "anthropic_usage_receipt": "monotone-visible-uncached-v3",
        "openai_usage_receipt": "consistent-reasoning-subset-and-total-v2",
        "token_limit_usage_receipt": "positive-billable-output-v1",
        "receipt_policy_scope": "frozen-run-v1",
        "openai_incomplete_reason": ("max_output_tokens", "content_filter"),
        "openai_content_filter": "terminal-refusal",
        "request_seconds": {"ordinary": ORDINARY_REQUEST_SECONDS, "final": FINAL_REQUEST_SECONDS},
        "lease_seconds": {"ordinary": ORDINARY_LEASE_SECONDS, "final": FINAL_LEASE_SECONDS},
        "request_deadline": "absolute-stage-task-and-claim-through-response-v3",
        "wire_send_window": "original-utc-claim-cutoff-and-monotonic-deadline",
        "worker_seconds": {"soft": TASK_SOFT_LIMIT_SECONDS, "hard": TASK_HARD_LIMIT_SECONDS,
                           "visibility": VISIBILITY_TIMEOUT_SECONDS, "persistence": PERSISTENCE_MARGIN_SECONDS},
    }
