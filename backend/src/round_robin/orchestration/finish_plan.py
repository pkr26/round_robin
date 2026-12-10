"""Offline, frozen funding bounds for the temporary real-model finish path."""

from copy import deepcopy
from decimal import Context, Decimal, DecimalException, ROUND_CEILING, localcontext
import json

from round_robin.database.services import canonical_hash
from round_robin.providers.base import PROVIDERS, ProviderFailure, ProviderRequest
from round_robin.providers.context import configured_context_policy, packet_byte_limits
from round_robin.providers.final_roles import final_role_failover_enabled
from round_robin.providers.inference import inference_settings, request_output_ceiling


FINISH_RESERVE_POLICY = "real-model-v0-finish-reserve-v1"
FINAL_ROLES = ("synthesis", "audit")


def finish_reserve_policy_descriptor() -> dict:
    return {
        "version": FINISH_RESERVE_POLICY,
        "packet_bound": "frozen-stage-byte-ceiling",
        "wire_bound": "twice-packet-bytes-plus-exact-repair-envelope-v1",
        "input_protocol_margin": 4096,
        "output_bound": "full-frozen-billable-output-tokens",
        "money_rounding": "each-call-up-to-six-decimal-places",
        "targets": "all-declared-potential-targets-independent-audit",
        "maximum_logical_calls": 2,
        "maximum_infrastructure_claims": 3,
        "mandatory_path": {"intake": 2, "independent_proposals": 6, "final_roles": 4},
        "public_research": "requires-disabled",
        "correction": "consume-existing-logical-call-reserve",
        "limits": "original-operator-ceilings",
    }


def finish_reserve_enabled(configuration: dict) -> bool:
    if "finish_reserve_policy" not in configuration:
        if "finish_cost_plan" in configuration or "finish_cost_plan_hash" in configuration:
            raise ValueError("Missing frozen finish reserve policy")
        return False
    if (configuration["finish_reserve_policy"] != FINISH_RESERVE_POLICY
            or type(configuration["finish_reserve_policy"]) is not str
            or configuration.get("mode") != "live"
            or not final_role_failover_enabled(configuration)):
        raise ValueError("Unsupported frozen finish reserve policy")
    return True


def _rate(value) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("Invalid frozen price")
    return number


def _stage_bound(configuration, provider, stage):
    """Price the adapter's existing byte tariff without keys or external I/O.

    The packet is a JSON string inside the provider payload. Escaping that
    string adds at most one byte per original UTF-8 byte. Everything outside
    it is rendered by the real payload builder, including the provider schema,
    repair instructions, model and the largest permitted inference controls.
    Repair diagnostics and all later discussion metadata occupy packet space.
    """
    from round_robin.providers.http import HTTPProvider

    settings = inference_settings(configuration, provider, stage)
    pricing = configuration["pricing"][provider]
    output_bound = pricing["billable_output_bound_tokens"]
    if type(output_bound) is not int or not 4096 <= output_bound <= 200_000:
        raise ValueError("Invalid frozen output bound")
    cap = min(output_bound, request_output_ceiling(
        stage, reasoning_effort=settings.reasoning_effort, truncation_retry=True))
    request = ProviderRequest(
        "run_finish_plan", "step_finish_plan", stage, stage, {}, [], [], frozenset(),
        cap, settings.timeout_seconds, repair=True,
        reasoning_effort=settings.reasoning_effort, stream=settings.stream, truncation_retry=True,
        real_model_policy=configured_context_policy(configuration),
        advisory_policy=configuration.get("advisory_policy"),
    )
    # _payload is a pure serializer; conservative_bound/generate and _gate are
    # deliberately not called, and the synthetic key never leaves this method.
    _, _, payload = HTTPProvider(provider, configuration, api_key="offline-finish-plan")._payload(request)
    if provider == "openai":
        payload["input"][0]["content"] = ""
    elif provider == "anthropic":
        payload["messages"][0]["content"] = ""
    else:
        payload["contents"][0]["parts"][0]["text"] = ""
    total_packet, initial_packet = packet_byte_limits(request.real_model_policy)
    packet_limit = initial_packet if stage in {"intake", "proposal"} else total_packet
    input_bound = len(json.dumps(payload, ensure_ascii=False).encode()) + 2 * packet_limit + 4096
    context = configuration["capabilities"][provider]["context_window_tokens"]
    if type(context) is not int:
        raise ValueError("Invalid frozen context")
    bound = (Decimal(input_bound) * _rate(pricing["input_usd_per_million"])
             + Decimal(output_bound) * _rate(pricing["output_usd_per_million"])) / Decimal(1_000_000)
    # Money views and saved holds accept six fractional places. Round each
    # allowance upward before aggregating so serialization never reduces it.
    bound = bound.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
    return {
        "model": configuration["models"][provider],
        "pricing_version": pricing["version"],
        "input_bound": input_bound,
        "billable_output_bound_tokens": output_bound,
        "call_bound_usd": format(bound, "f"),
        "context_fits": input_bound + output_bound <= context,
    }


def _build_finish_cost_plan(configuration: dict) -> dict:
    with localcontext(Context(prec=128)):
        synthesis = list(dict.fromkeys([
            configuration.get("moderators", {}).get("synthesis", "openai"),
            *configuration["fallbacks"]["synthesis"],
        ]))
        auditors = configuration["fallbacks"]["audit"]
        intake = list(dict.fromkeys([
            configuration.get("moderators", {}).get("intake", "openai"),
            *configuration["fallbacks"]["intake"],
        ]))
        if any(provider not in PROVIDERS for provider in [*synthesis, *auditors, *intake]):
            raise ValueError("Invalid frozen finish target")
        targets = {
            "intake": intake,
            "proposal": list(PROVIDERS),
            "synthesis": synthesis,
            "audit": [provider for provider in auditors if any(provider != synth for synth in synthesis)],
        }
        priced = {stage: {provider: _stage_bound(configuration, provider, stage)
                          for provider in providers} for stage, providers in targets.items()}
        role_bounds = {role: max((Decimal(item["call_bound_usd"]) for item in priced[role].values()),
                                default=Decimal("0")) for role in FINAL_ROLES}
        protected = 2 * sum(role_bounds.values(), Decimal("0"))
        intake_bound = max((Decimal(item["call_bound_usd"]) for item in priced["intake"].values()),
                           default=Decimal("0"))
        maximum = protected + 2 * intake_bound + 2 * sum(
            (Decimal(item["call_bound_usd"]) for item in priced["proposal"].values()), Decimal("0"))
        limits = configuration["limits"]
        independent = all(any(auditor != synth for auditor in auditors) for synth in synthesis)
        contexts_fit = all(item["context_fits"] for providers in priced.values() for item in providers.values())
        funded = maximum <= Decimal(str(limits["per_run_usd"]))
        # Reserving a correction must never manufacture a second call when the
        # operator deliberately accepted only one call per logical role.
        requests_fit = limits["max_requests"] >= 12 and limits["max_calls_per_step"] >= 2
        research = configuration.get("research", {})
        research_disabled = isinstance(research, dict) and research.get("enabled", False) is False
        feasible = independent and contexts_fit and funded and requests_fit and research_disabled
        return {
            "version": FINISH_RESERVE_POLICY,
            "currency": "USD",
            "maximum_logical_calls": 2,
            "maximum_infrastructure_claims": 3,
            "maximum_requests": 12,
            "targets": targets,
            "provider_stage_bounds": priced,
            "per_role_call_bound_usd": {role: format(bound, "f") for role, bound in role_bounds.items()},
            "protected_finish_usd": format(protected, "f"),
            "maximum_usd": format(maximum, "f"),
            "feasible": feasible,
            "blocker_code": None if feasible else "finish_money_reserve",
        }


def finish_cost_plan(configuration: dict) -> dict:
    """Validate and return a saved quote against its original frozen inputs."""
    try:
        if not finish_reserve_enabled(configuration):
            raise ValueError("Missing frozen finish reserve policy")
        plan = _build_finish_cost_plan(configuration)
        if (configuration.get("finish_cost_plan") != plan
                or configuration.get("finish_cost_plan_hash") != canonical_hash(plan)
                or configuration.get("finish_policy", {}).get("reserved_usd") != plan["protected_finish_usd"]):
            raise ValueError("Frozen finish cost plan changed")
        return plan
    except (KeyError, TypeError, DecimalException, ProviderFailure) as exc:
        raise ValueError("Invalid frozen finish cost plan") from exc


def configure_finish_reserve(configuration: dict) -> dict:
    """Build a new preflight quote; never reinterpret an accepted legacy run."""
    from round_robin.providers.http import request_contract_hash
    from round_robin.providers.inference import inference_enabled

    configured = deepcopy(configuration)
    configured["finish_reserve_policy"] = FINISH_RESERVE_POLICY
    if not finish_reserve_enabled(configured):
        raise ValueError("Missing frozen finish reserve policy")
    try:
        plan = _build_finish_cost_plan(configured)
    except (KeyError, TypeError, DecimalException, ProviderFailure) as exc:
        raise ValueError("Invalid frozen finish cost plan") from exc
    configured["finish_cost_plan"] = plan
    configured["finish_cost_plan_hash"] = canonical_hash(plan)
    configured["finish_policy"] = {**configured["finish_policy"], "reserved_usd": plan["protected_finish_usd"]}
    configured["request_contract_hash"] = request_contract_hash(
        inference=inference_enabled(configured), real_model=True, advisory=True, final_roles=True,
        finish_reserve=True,
    )
    return configured


def finish_funding_available(session, owner_id, configuration, policies) -> bool:
    """Check current aggregate headroom while the caller holds policy locks."""
    from sqlalchemy import select
    from round_robin.database.models import BudgetOperation, utcnow
    from .budget import BudgetDenied, amount, operations_exposure

    with localcontext(Context(prec=128)):
        plan = finish_cost_plan(configuration)
        if not plan["feasible"]:
            return False
        maximum = Decimal(plan["maximum_usd"])
        now = utcnow()
        operations = list(session.scalars(select(BudgetOperation).execution_options(populate_existing=True)))
        owner_operations = [operation for operation in operations if operation.owner_id == owner_id]
        limits = configuration["limits"]
        try:
            for policy, exposure, prefix in (
                (policies[0], operations, "deployment"), (policies[1], owner_operations, "owner"),
            ):
                for period, default in (("daily", "10"), ("monthly", "50")):
                    configured = policy.metadata_json.get(f"{period}_usd", policy.limit_usd if period == "daily" else "0")
                    key = f"{prefix}_{period}_usd"
                    frozen = limits.get(key, configuration.get("aggregate_funding", {}).get(key, default))
                    if operations_exposure(exposure, period=period, now=now) + maximum > min(amount(configured), amount(frozen)):
                        return False
        except (BudgetDenied, DecimalException, ValueError, TypeError, AttributeError):
            return False
        return True


def finish_cost_quote(configuration: dict) -> dict:
    plan = finish_cost_plan(configuration)
    return {
        "currency": "USD", "maximum_usd": plan["maximum_usd"],
        "protected_finish_usd": plan["protected_finish_usd"], "expected_usd": None,
        "feasible": plan["feasible"], "basis": "conservative_bounds",
    }
