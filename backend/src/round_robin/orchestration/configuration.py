"""A frozen live run never silently adopts a replacement model/price/config."""

from datetime import datetime

from pydantic import ValidationError
from round_robin.configuration import settings
from round_robin.database.models import utcnow
from round_robin.database.services import canonical_hash
from round_robin.operations.config_files import read_operator_configuration
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.schemas.briefs import DraftBrief
from .budget import BudgetDenied, aware


class OperatorConfigurationReadFailed(BudgetDenied):
    """The operator configuration file could not be read."""


def verify_execution_mode(run, *, operator_settings=None):
    """New paid work requires this process's explicit live execution mode."""
    configured = operator_settings or settings
    mode = run.configuration.get("mode", "simulated")
    if mode != "simulated" and (mode != "live" or getattr(configured, "execution_mode", None) != "live"):
        raise BudgetDenied("dispatch_paused")


def verify_dispatch_configuration(session, run):
    """Verify new work without making a racing storage pause terminal."""
    verify_execution_mode(run)
    try:
        return verify_frozen_configuration(run)
    except OperatorConfigurationReadFailed:
        from .pauses import sync_durability_pause_state

        # The operator file read may overlap a writer that records its
        # independent marker before obtaining the deployment policy lock.
        pause = sync_durability_pause_state(session, run)
        if pause.paused or (pause.cutoff_pending and not run.configuration.get("active_clock_invalid")):
            raise BudgetDenied("durability_compromised") from None
        raise


def verify_frozen_briefs(run):
    """Reject corrupt saved inputs before authorizing another provider call."""
    try:
        DraftBrief.model_validate(run.input_snapshot)
        if "resolved_brief" in run.configuration:
            DraftBrief.model_validate(run.configuration["resolved_brief"])
    except ValidationError:
        raise BudgetDenied("invalid_frozen_inputs") from None


def verify_saved_discussion(session, run, *, published_report=None, permit_pre_journal=False):
    """Fence work if the persisted objection ledger cannot be trusted."""
    from round_robin.database.record_integrity import verify_committed_steps
    from round_robin.research.claims import ClaimRejected
    from round_robin.research.discussion import verify_discussion_provenance
    try:
        verify_committed_steps(session, run)
        return verify_discussion_provenance(session, run, published_report=published_report, permit_pre_journal=permit_pre_journal)
    except (ClaimRejected, ValueError, RecursionError):
        raise BudgetDenied("discussion_integrity_failed") from None


def verify_frozen_configuration(
    run, *, operator_settings=None, paused_configuration_hash=None, authorized_configuration_expires_at=None,
) -> datetime | None:
    """Verify the frozen configuration and return its earliest live text expiry."""
    if run.configuration.get("visual_configuration") is True:
        from round_robin.providers.images import ImageFundingLocked, verify_image_configuration
        try:
            verify_image_configuration(run.configuration, operator_settings)
        except ImageFundingLocked:
            raise BudgetDenied("visual_configuration_changed_or_unfunded") from None
        return
    from round_robin.providers.advisory import configured_advisory_policy
    from round_robin.providers.context import configured_context_policy
    from round_robin.providers.final_roles import final_role_failover_enabled
    from .finish_plan import finish_cost_plan, finish_reserve_enabled
    from round_robin.providers.http import request_contract_hash
    try:
        context_policy = configured_context_policy(run.configuration)
        advisory_policy = configured_advisory_policy(run.configuration)
        final_roles = final_role_failover_enabled(run.configuration)
        finish_reserve = finish_reserve_enabled(run.configuration)
        if finish_reserve:
            finish_cost_plan(run.configuration)
    except ValueError:
        raise BudgetDenied("frozen_request_contract_changed") from None
    if run.configuration.get("mode", "simulated") == "simulated":
        saved_contract = run.configuration.get("request_contract_hash")
        if context_policy is not None and saved_contract != request_contract_hash(
            real_model=True, advisory=advisory_policy is not None, final_roles=final_roles,
            finish_reserve=finish_reserve,
        ):
            raise BudgetDenied("frozen_request_contract_changed")
        # Historical simulations did not verify today's request contract. Only
        # recognize the frozen policies' hashes when detecting missing markers.
        # The recognized legacy default cannot be a missing policy marker.
        # Other historical hashes retain the same permissive simulation rule.
        if (context_policy is None and saved_contract is not None
                and saved_contract != request_contract_hash() and any(
            saved_contract == request_contract_hash(inference=inference, real_model=True,
                advisory=advisory, final_roles=final_roles, finish_reserve=finish_reserve)
            for inference in (False, True)
            for advisory in (False, True)
            for final_roles in (False, True) if advisory or not final_roles
            for finish_reserve in (False, True) if final_roles or not finish_reserve
        )):
            raise BudgetDenied("frozen_request_contract_changed")
        return
    configured = operator_settings or settings
    if not configured.paid_access_enabled or configured.provider_config_file is None:
        raise BudgetDenied("operator_funding_disabled")
    try:
        expiry = aware(datetime.fromisoformat(run.configuration["expires_at"]))
        if authorized_configuration_expires_at is not None:
            expiry = min(expiry, aware(datetime.fromisoformat(authorized_configuration_expires_at)))
        if expiry <= utcnow():
            raise BudgetDenied("frozen_configuration_expired")
        try:
            raw = read_operator_configuration(configured.provider_config_file)
        except OSError:
            # Only the receipt path supplies the hash and expiry captured in
            # its original authorization to save already-paid output.
            bound = paused_configuration_hash
            if (authorized_configuration_expires_at is None
                    or not isinstance(bound, str) or len(bound) != 64
                    or any(character not in "0123456789abcdef" for character in bound)
                    or bound != run.configuration.get("operator_configuration_hash")):
                raise OperatorConfigurationReadFailed("frozen_configuration_unavailable") from None
            current = None
        else:
            current = ProviderConfiguration.model_validate_json(raw)
        now = utcnow()
        if expiry <= now:
            raise BudgetDenied("frozen_configuration_expired")
        if current is not None:
            if (current.expires_at <= now
                    or canonical_hash(current.model_dump(mode="json")) != run.configuration["operator_configuration_hash"]):
                raise BudgetDenied("frozen_configuration_changed")
            expiry = min(expiry, current.expires_at)
        if configured.deployment_epoch != run.deployment_epoch:
            raise BudgetDenied("execution_epoch_changed")
        from round_robin.providers.inference import INFERENCE_POLICY, inference_enabled, supports_inference
        inference = run.configuration.get("inference_policy")
        if (inference is not None and (inference != INFERENCE_POLICY or not inference_enabled(run.configuration)
                                       or not supports_inference(run.configuration))):
            raise BudgetDenied("frozen_request_contract_changed")
        if run.configuration.get("request_contract_hash") != request_contract_hash(
            inference=inference is not None, real_model=context_policy is not None,
            advisory=advisory_policy is not None,
            final_roles=final_roles,
            finish_reserve=finish_reserve,
        ):
            raise BudgetDenied("frozen_request_contract_changed")
        return expiry
    except BudgetDenied:
        raise
    except (KeyError, ValueError, TypeError, OSError):
        raise BudgetDenied("frozen_configuration_unavailable") from None
