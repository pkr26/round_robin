from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from round_robin.configuration import REAL_MODEL_V0_KEY, run_uses_real_model_v0
from round_robin.database.models import BriefRevision, Draft, PreflightRecord, Run, Upload, utcnow
from round_robin.database.services import append_event, canonical_hash, enqueue, lock_policies, new_id
from round_robin.schemas.application import PreflightRequest, StartRun
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.schemas.views import PreflightView, RunView
from round_robin.research.reuse import ClaimRejected, import_parent_items, selected_parent_manifest
from .auth import get_db, require_owner
from .commands import aware, command_begin, command_commit, fail, owned_meeting
from .lineage import capture_parent_replacement, replace_active_parent

router = APIRouter()
PROVIDERS = ["openai", "anthropic", "google"]


def run_configuration(settings, mode: str) -> dict:
    # Live is fail closed: a key alone never constitutes pricing or funding approval.
    configuration = {"mode": mode, "funded": False, "deployment_epoch": settings.deployment_epoch, "protocol": "independent_review_provisional", "models": {provider: f"simulated-{provider}-v1" for provider in PROVIDERS}, "pricing": {}, "capabilities": {provider: {"structured_text": True} for provider in PROVIDERS}, "limits": {"max_requests": 24, "max_calls_per_step": 2, "active_seconds": 600, "per_run_usd": "2", "owner_daily_usd": "10", "owner_monthly_usd": "50"}, "finish_policy": {"reserved_usd": "0.40", "reserved_requests": 2, "reserved_active_seconds": 190, "version": "runtime-finish-v1"}, "fallbacks": {stage: list(PROVIDERS) for stage in ("intake", "synthesis", "audit")}}
    if mode == "live" and settings.provider_config_file is not None:
        try:
            from round_robin.operations.config_files import read_operator_configuration
            frozen = ProviderConfiguration.model_validate_json(read_operator_configuration(settings.provider_config_file))
            if frozen.expires_at <= utcnow():
                raise ValueError("configuration_expired")
        except Exception:
            fail("provider_configuration_invalid", "Operator provider configuration is missing, expired or invalid", 422)
        configuration = {**frozen.model_dump(mode="json"), "operator_configuration_hash": canonical_hash(frozen.model_dump(mode="json")), "mode": "live", "funded": bool(settings.paid_access_enabled), "deployment_epoch": settings.deployment_epoch}
        # Freeze the lower accepted owner ceilings; current policy can lower them again.
        from decimal import Decimal
        configuration["limits"]["owner_daily_usd"] = str(min(Decimal(configuration["limits"]["owner_daily_usd"]), Decimal(configuration["aggregate_funding"]["owner_daily_usd"])))
        configuration["limits"]["owner_monthly_usd"] = str(min(Decimal(configuration["limits"]["owner_monthly_usd"]), Decimal(configuration["aggregate_funding"]["owner_monthly_usd"])))
    # Freeze ROUND_ROBIN_REAL_MODEL_V0 with the run; later dispatches read this key, never the environment. A run
    # without the key keeps the standard behaviour, so the configuration is unchanged while the flag is off.
    real_model_v0 = getattr(settings, "real_model_v0", False) is True
    if real_model_v0:
        configuration[REAL_MODEL_V0_KEY] = True
    # Freeze each stage's effort, output cap and timeout ceiling, with the operator's per-stage efforts for a live run
    # (prompt-context-engineering-1; worker/tasks.py request_limits). A run frozen before this key keeps legacy limits.
    from round_robin.providers.base import stage_requests
    configuration["stage_requests"] = stage_requests(configuration.get("stage_efforts"))
    from round_robin.providers.http import request_contract_hash
    configuration["request_contract_hash"] = request_contract_hash(real_model_v0)
    # Pin the current protocol version: its name, profile and digest. The run executes that version to its end, whatever
    # version is current later (orchestration/protocol.py; orchestration-control-8, docs/adr/0013).
    from round_robin.orchestration.protocol import policy_descriptor
    configuration["discussion_policy"] = policy_descriptor()
    return configuration


#: The modes a run is preflighted in (schemas/application.py PreflightRequest).
MODES = ("simulated", "live")


def council_configuration(settings, mode: str, depth: str) -> dict:
    """A council run's configuration: run_configuration's, with its protocol named by the current spec of ``depth``
    (deliberation/spec.py current_spec) and that spec's pin added. SpecError for a mode other than those of ``MODES``, or
    a depth with no current spec."""
    from round_robin.deliberation.spec import SpecError, current_spec
    if type(mode) is not str or mode not in MODES:
        raise SpecError("A run is preflighted in one of MODES")
    spec = current_spec(depth)
    return {**run_configuration(settings, mode), "protocol": spec.protocol_version, **spec.pin}


def configuration_for(settings, mode: str, protocol: str | None, depth: str | None) -> dict:
    """The configuration a run of ``protocol`` freezes: council_configuration's for council-v1 and run_configuration's for
    None. SpecError for another protocol, or a mode other than those of ``MODES``."""
    from round_robin.deliberation.spec import SpecError
    if type(mode) is not str or mode not in MODES or protocol is not None and (type(protocol) is not str or protocol != "council-v1"):
        raise SpecError("A run is preflighted in one of MODES, with the protocol council-v1 or none")
    return run_configuration(settings, mode) if protocol is None else council_configuration(settings, mode, depth)


def pinned_depth(configuration) -> str:
    """The depth of the spec a council preflight's configuration pins; preflight_stale when it pins no released spec."""
    from round_robin.deliberation.spec import SpecError, pinned_spec
    try:
        return pinned_spec(configuration).depth
    except SpecError:
        fail("preflight_stale", "Configuration changed after preflight")


# What a council's preflight and Start say, each with a control that exists (docs/adr/0032).
SPEC_UNSUPPORTED = "This release cannot run the council protocol this meeting would pin; start a standard meeting."
SHORTEN = "Deselect a file, upload a shorter one or shorten the brief, then save the draft"
EVIDENCE_LIMITS = {"characters": "hold more than {:,} characters of evidence", "passages": "make more than {:,} passages of evidence"}
FILES_UNBOUND = ("The advisers will read the selected files, but no file is tied to an option yet, so a verdict that rests only on a file does not count. "
                 "Copy what an option must be judged on into “Selected supporting text” too, then save the draft.")


def council_seat_error(spec, seats, frame, pack) -> tuple[str, str] | None:
    """The first of ``seats`` whose model cannot take its opening on ``frame`` and ``pack`` at the cap and effort that ``spec``
    pins (deliberation/packets.py unfit, which the worker's request builder and the vendor's adapter ask again), as a (code,
    message) pair, or None: council_seat_unsupported for the effort, and council_context_limit for the context window."""
    from round_robin.deliberation.packets import opening_packet, unfit
    stage = spec.stage("opening")
    for seat in seats:
        broken = unfit(pack, opening_packet(frame, pack, seat.card).view(), seat.capacity, cap=stage.max_output_tokens, effort=stage.effort)
        if broken is not None and broken.limit == "effort":
            return "council_seat_unsupported", (f"{seat.model} does not take the reasoning effort of a council's opening; configure another model for "
                                                f"{seat.vendor} or start a standard meeting.")
        if broken is not None:
            return "council_context_limit", (f"The brief and its files are too long for {seat.model}: one call needs about {broken.found:,} tokens, and it may "
                                             f"use {broken.most:,}. {SHORTEN}, or configure a model with a larger context window.")
    return None


def council_input_error(draft, reuse, configuration, documents) -> tuple[str, str] | None:
    """The first reason a draft does not start a council meeting under ``configuration`` with ``documents``, the passages of its
    files, as a (code, message) pair, or None: the configuration pins no released spec, or one the Council's executor refuses
    (orchestration/council.py refusal), both protocol_spec_unsupported; orchestration/council_store.py
    CouncilRunState.seat_plans refuses that spec under the configuration, as it does a model name longer than a seat holds
    (council_seat_unsupported); the draft reuses a parent's items, or follows up an earlier meeting
    (council_input_unsupported); its brief has no Frame (domain/frame.py frame_from_brief), or its Frame's evidence pack fails
    to build (council_brief_unsupported); its evidence passes a limit (deliberation/agenda.py evidence_excess,
    council_evidence_limit); or ``council_seat_error`` gives one."""
    from zoneinfo import ZoneInfo
    from round_robin.deliberation.agenda import build_pack, evidence_excess
    from round_robin.deliberation.spec import SpecError, pinned_spec
    from round_robin.domain.frame import frame_from_brief
    from round_robin.orchestration.council import refusal
    from round_robin.orchestration.council_store import CouncilRunState, CouncilStateError
    from round_robin.schemas.briefs import DraftBrief
    try:
        spec = pinned_spec(configuration)
    except SpecError:
        return "protocol_spec_unsupported", SPEC_UNSUPPORTED
    if refusal(spec) is not None:
        return "protocol_spec_unsupported", SPEC_UNSUPPORTED
    try:
        seats = CouncilRunState.seat_plans(spec, configuration)
    except CouncilStateError:
        return "council_seat_unsupported", "A council seat takes a model name of 1 to 120 characters; configure one for each provider or start a standard meeting."
    if reuse:
        return "council_input_unsupported", "A council meeting takes no reused items yet; deselect them or start a standard meeting."
    if draft.parent_run_id:
        return "council_input_unsupported", "A council meeting cannot follow up an earlier meeting yet; start it from a new meeting."
    try:
        frame = frame_from_brief(DraftBrief.model_validate(draft.payload))
        broken = evidence_excess(frame, documents)
        if broken is not None:
            return "council_evidence_limit", f"The brief and its files {EVIDENCE_LIMITS[broken.limit].format(broken.most)}, the most a council meeting reads. {SHORTEN}."
        pack = build_pack(frame, documents, valuation_date=utcnow().astimezone(ZoneInfo(frame.timezone)).date())
    except ValueError as error:
        return "council_brief_unsupported", (f"The brief cannot be framed for a council meeting: {str(error)[:300]}. Change the brief and save the draft, or start a "
                                             "standard meeting.")
    return council_seat_error(spec, seats, frame, pack)


def council_preflight_error(session: Session, draft, owner: str, reuse, configuration, manifest) -> tuple[str, str] | None:
    """What ``council_input_error`` gives for the draft with the files that ``manifest`` names, read as its run will read them
    (orchestration/council_store.py run_documents), or input_hash_invalid when one no longer holds the text it was saved
    with."""
    from round_robin.orchestration.council_store import CouncilStateError, run_documents
    try:
        documents = run_documents(session, manifest, draft.payload.get("selected_attachment_ids", []), meeting_id=draft.meeting_id, owner_id=owner)
    except CouncilStateError:
        return "input_hash_invalid", "A selected file no longer holds the text it was saved with. Deselect it and upload it again, then save the draft."
    return council_input_error(draft, reuse, configuration, documents)


def selected_manifest(session: Session, meeting_id: str, owner: str, brief: dict) -> list[dict]:
    manifest = []
    for input_id in brief.get("selected_attachment_ids", []):
        item = session.get(Upload, input_id)
        if not item or item.meeting_id != meeting_id or item.owner_id != owner or item.status != "ready" or not item.sha256 or set(item.recipients) != set(PROVIDERS):
            fail("input_scope_invalid", "A selected file is missing or not ready. Deselect it or upload it again, then save the draft.")
        manifest.append({"id": item.id, "sha256": item.sha256, "recipients": PROVIDERS, "byte_size": item.byte_size})
    return manifest


def input_packet_error(session, meeting_id, owner, brief, manifest, reuse, *, real_model_v0=False):
    """The first reason the selected input cannot fit the run's proposal packet, or None.

    ``real_model_v0`` is the value frozen into the run's configuration, so preflight, Start and a
    clarification apply the same initial packet ceiling as the run's own requests (providers.base.packet_ceilings).
    """
    from round_robin.providers.base import ProviderFailure, packet_ceilings
    from round_robin.orchestration.budget import BudgetDenied
    from round_robin.orchestration.controller import plan_input_evidence
    from round_robin.research.currencies import minor_units
    ceilings = packet_ceilings(real_model_v0)
    try:
        for currency in {brief["currency"], *(component["currency"] for option in brief["options"] for component in option["cost_components"])}:
            minor_units(currency)
        # Imported parent passages occupy the same 24-record packet. Their
        # final child IDs are allocated at Start, but their count is frozen now.
        future_run_id = "run_" + "0" * 32
        resolved, _, records, _ = plan_input_evidence(session, brief, run_id=future_run_id, meeting_id=meeting_id,
            owner_id=owner, manifest=manifest,
            existing_ids={f"parent_passage_{index}" for index, item in enumerate(reuse) if item["kind"] == "evidence"})
        # Admit encoded provider input, not character counts. Keep mandatory
        # downstream discussion space separate from the frozen initial input.
        # Size a proposal packet built as the run builds one (worker/tasks.py build_request): the brief bound to its
        # evidence IDs by plan_input_evidence, its calculations and the run's cost date (calculation-readiness-7).
        from round_robin.providers.base import ProviderFailure, ProviderRequest
        from round_robin.orchestration.reporting import comparison_data
        from round_robin.schemas.briefs import DraftBrief
        import hashlib
        passages = [{"id": identity, "run_id": future_run_id, "owner_id": owner,
            "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(), "origin": "user_supplied",
            "verification_status": "user_supplied", "verified_at": utcnow().isoformat(),
            "time_sensitive": True, "origin_group": identity, **metadata} for identity, text, metadata in records]
        imported_claims = []
        from round_robin.database.models import EvidenceRecord
        from round_robin.database.claim_models import ClaimVersion
        for item in reuse:
            model = EvidenceRecord if item["kind"] == "evidence" else ClaimVersion
            row = session.get(model, item["id"])
            if row is not None:
                (passages if item["kind"] == "evidence" else imported_claims).append(row.content)
        from zoneinfo import ZoneInfo
        as_of = utcnow().astimezone(ZoneInfo(resolved.get("timezone", "America/Phoenix"))).date()
        _, calculations = comparison_data(DraftBrief.model_validate(resolved), as_of=as_of)
        refs = {item["id"] for item in passages + imported_claims + calculations}
        packet = ProviderRequest(future_run_id, "step_preflight", "proposal", "openai", resolved,
            passages, [], frozenset(refs), 3072, 90, calculations=tuple(calculations), claims=tuple(imported_claims),
            cost_as_of=as_of.isoformat(), real_model_v0=real_model_v0).packet()
        import json
        encoded = len(json.dumps(packet, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
        # Imported items gain child IDs/provenance/hash metadata at Start.
        if encoded + 500 * len(reuse) > ceilings.initial_packet_bytes:
            raise BudgetDenied("context_limit_downstream_reserve")
    except ProviderFailure:
        return "context_limit_packet_bytes", "The complete UTF-8 evidence packet exceeds the provider context limit. Select shorter excerpts before starting."
    except BudgetDenied as error:
        messages = {
            "context_limit_selected_passages": "Selected attachments, structured quotes and reused passages exceed the 24-passage evidence limit. Select shorter excerpts or fewer sources.",
            "context_limit_structured_quote": "A structured quote exceeds 2,000 characters. Split its cost and rate lines across distinct source references or shorten their text.",
            "hard_requirement_limit_preserve_explicit_budget_deadline": "Leave room within 20 hard requirements for the explicit budget and deadline.",
            "context_limit_downstream_reserve": "Selected input leaves insufficient room for mandatory proposal, objection and audit context. Select shorter excerpts before starting.",
        }
        return str(error), messages.get(str(error), "Selected input content no longer matches its immutable scope; review the attachments.")
    except ValueError:
        return "unsupported_currency", "Use a currency with a supported ISO 4217 minor unit; unsupported currency codes cannot be priced."
    return None


@router.post("/api/meetings/{meeting_id}/preflight", response_model=PreflightView)
def preflight(meeting_id: str, body: PreflightRequest, request: Request, owner=Depends(require_owner), session: Session = Depends(get_db)):
    with session.begin():
        kind = "preflight"
        # selected_parent_items, protocol and depth stay out of the command body when left empty, so a legacy preflight's
        # body holds the fields it held before protocol and depth were added.
        command_body = body.model_dump(mode="json", exclude={name for name in ("selected_parent_items", "protocol", "depth") if not getattr(body, name)})
        prior = command_begin(session, request, owner, body.command_id, kind, {"meeting_id": meeting_id, **command_body})
        if prior:
            return prior.result
        policies = lock_policies(session, owner) if body.mode == "live" else None
        owned_meeting(session, meeting_id, owner, lock=True)
        draft = session.get(Draft, meeting_id)
        if draft.revision != body.expected_draft_revision:
            fail("draft_conflict", "Review the latest draft revision before preflight", retry_scope="read")
        manifest = selected_manifest(session, meeting_id, owner, draft.payload)
        try:
            reuse = selected_parent_manifest(session, draft, owner, [item.model_dump(mode="json") for item in body.selected_parent_items])
        except ValueError:
            fail("reuse_scope_invalid", "Select exact immutable items from this draft's parent in the same meeting")
        parent_replacement = capture_parent_replacement(session, draft, owner)
        if body.protocol is not None and not request.app.state.settings.council:
            fail("council_disabled", "Council meetings are off in this deployment (ROUND_ROBIN_COUNCIL)", 409)
        configuration = configuration_for(request.app.state.settings, body.mode, body.protocol, body.depth)
        blockers, warnings = [], []
        if body.protocol is not None:
            packet_error = council_preflight_error(session, draft, owner, reuse, configuration, manifest)
        else:
            packet_error = input_packet_error(session, meeting_id, owner, draft.payload, manifest, reuse, real_model_v0=run_uses_real_model_v0(configuration))
        if packet_error:
            blockers.append(packet_error[1])
        if body.protocol is not None and manifest:
            warnings.append(FILES_UNBOUND)
        if body.mode == "live" and not configuration.get("funded"):
            blockers.append("Live provider access requires frozen validated pricing, capabilities and an explicitly funded operator policy; this configuration is not funded.")
        if policies and any(policy.spending_locked for policy in policies):
            blockers.append("Operator or owner spending policy is locked; configure funding and explicitly unlock before Start.")
        candidates = [option for option in draft.payload["options"] if option["role"] == "candidate"]
        if body.protocol is None and (len(candidates) < 2 or draft.payload.get("horizon_months") is None):
            warnings.append("An intake confirmation will be required before proposals; missing facts remain unknown.")
        if body.protocol is None and not any(option["role"] == "status_quo" for option in draft.payload["options"]):
            warnings.append("No status-quo option was supplied; intake must consider keeping or deferring the current approach.")
        now = utcnow()
        payload = {"id": new_id("preflight"), "meeting_id": meeting_id, "draft_revision": draft.revision, "draft_hash": canonical_hash(draft.payload), "configuration_hash": canonical_hash(configuration), "fingerprint": canonical_hash({"brief": draft.payload, "inputs": manifest, "configuration": configuration}), "input_manifest": manifest, "recipients": PROVIDERS, "approved_public_terms": draft.payload["public_research_terms"], "public_research": {"recipient": "Brave Search" if configuration.get("research", {}).get("enabled") else None, "approved_public_region": configuration.get("research", {}).get("approved_public_region", ""), "enabled": bool(configuration.get("research", {}).get("enabled")), "query_templates": ["comparison_v1", "costs_v1", "counterevidence_v1"]}, "protocol": configuration["protocol"], "mode": body.mode, "limits": configuration["limits"], "finish_policy": configuration["finish_policy"], "configuration": configuration, "created_at": now.isoformat(), "expires_at": (now + timedelta(minutes=10)).isoformat(), "initial_admission_window_minutes": 30, "consumed_by_run_id": None, "blockers": blockers, "warnings": warnings, "paid_access_enabled": configuration.get("funded", False)}
        payload.update(reuse_manifest=reuse, parent_replacement=parent_replacement, parent_run_id=draft.parent_run_id)
        payload["fingerprint"] = canonical_hash({"brief": draft.payload, "inputs": manifest, "configuration": configuration,
            "reuse_manifest": reuse, "parent_run_id": draft.parent_run_id, "parent_replacement": parent_replacement})
        row = PreflightRecord(id=payload["id"], meeting_id=meeting_id, owner_id=owner, draft_revision=draft.revision, draft_hash=payload["draft_hash"], configuration_hash=payload["configuration_hash"], payload=payload, created_at=now, expires_at=now + timedelta(minutes=10))
        session.add(row)
        command_commit(session, request, owner, body.command_id, kind, payload, resource_id=row.id, meeting_id=meeting_id)
        return payload


@router.post("/api/meetings/{meeting_id}/runs", status_code=202, response_model=RunView)
def start_run(meeting_id: str, body: StartRun, request: Request, owner=Depends(require_owner), session: Session = Depends(get_db)):
    from .events import run_view
    with session.begin():
        command_body = body.model_dump(mode="json", exclude={"replace_parent_run_version"} if body.replace_parent_run_version is None else set())
        prior = command_begin(session, request, owner, body.command_id, "start", {"meeting_id": meeting_id, **command_body})
        if prior:
            return prior.result
        policies = lock_policies(session, owner)
        meeting = owned_meeting(session, meeting_id, owner, lock=True)
        draft = session.get(Draft, meeting_id)
        row = session.scalar(select(PreflightRecord).where(PreflightRecord.id == body.preflight_id, PreflightRecord.meeting_id == meeting_id, PreflightRecord.owner_id == owner).with_for_update())
        if row is None:
            fail("preflight_stale", "Preflight not found for this meeting")
        if row.consumed_by_run_id:
            fail("preflight_consumed", "A preflight authorizes only one run; obtain a new preflight")
        if aware(row.expires_at) <= utcnow():
            fail("preflight_expired", "The ten-minute preflight expired; review a fresh preflight")
        if draft.revision != body.expected_draft_revision or row.draft_revision != draft.revision or row.draft_hash != canonical_hash(draft.payload):
            fail("preflight_stale", "Draft changed after preflight; review it again")
        council = row.payload.get("protocol") == "council-v1"
        if council and not request.app.state.settings.council:
            fail("council_disabled", "Council meetings are off in this deployment (ROUND_ROBIN_COUNCIL)", 409)
        if row.configuration_hash != canonical_hash(configuration_for(request.app.state.settings, row.payload["mode"], row.payload.get("protocol") if council else None,
                                                                      pinned_depth(row.payload["configuration"]) if council else None)):
            fail("preflight_stale", "Configuration changed after preflight")
        if row.payload["input_manifest"] != selected_manifest(session, meeting_id, owner, draft.payload):
            fail("input_scope_invalid", "Selected inputs changed after preflight; review a fresh preflight.")
        try:
            accepted_reuse = row.payload.get("reuse_manifest", [])
            selections = [{key: item[key] for key in ("id", "kind", "version", "sha256")} for item in accepted_reuse]
            if row.payload.get("parent_run_id") != draft.parent_run_id or accepted_reuse != selected_parent_manifest(session, draft, owner, selections):
                raise ClaimRejected("Parent selection changed after preflight")
        except ValueError:
            fail("reuse_scope_invalid", "Selected parent content changed after preflight; review it again")
        if council:
            packet_error = council_preflight_error(session, draft, owner, accepted_reuse, row.payload["configuration"], row.payload["input_manifest"])
        else:
            packet_error = input_packet_error(session, meeting_id, owner, draft.payload, row.payload["input_manifest"], accepted_reuse,
                                              real_model_v0=run_uses_real_model_v0(row.payload["configuration"]))
        if packet_error:
            fail(*packet_error)
        if row.payload["blockers"]:
            fail("spending_locked", row.payload["blockers"][0])
        if row.payload["mode"] == "live" and any(policy.spending_locked for policy in policies):
            fail("spending_locked", "Operator or owner spending policy was locked after preflight")
        replace_active_parent(session, draft, owner, row.payload.get("parent_replacement"), body.replace_parent_run_version)
        from round_robin.orchestration.admission import ensure_queue_capacity
        from round_robin.orchestration.budget import BudgetDenied
        try:
            ensure_queue_capacity(session, owner, owner_limit=request.app.state.settings.max_queued_per_owner)
        except BudgetDenied:
            fail("quota_exceeded", "Owner or deployment queue limit reached", 429)
        now = utcnow()
        configuration = dict(row.payload["configuration"])
        configuration["input_manifest"] = row.payload["input_manifest"]
        run = Run(id=new_id("run"), meeting_id=meeting_id, owner_id=owner, parent_run_id=draft.parent_run_id, preflight_id=row.id, input_snapshot=draft.payload, configuration=configuration, initial_admission_expires_at=now + timedelta(minutes=30), deployment_epoch=request.app.state.settings.deployment_epoch, execution_fence=meeting.execution_fence)
        session.add(run)
        session.flush()
        try:
            imported_reuse = import_parent_items(session, run, accepted_reuse)
        except ClaimRejected:
            fail("reuse_scope_invalid", "Selected parent content changed after preflight; review it again")
        run.configuration = {**configuration, "reuse_manifest": imported_reuse}
        session.add(BriefRevision(id=new_id("brief"), run_id=run.id, version=1, kind="submitted", payload=draft.payload, command_id=str(body.command_id)))
        row.consumed_by_run_id = run.id
        row.payload = {**row.payload, "consumed_by_run_id": run.id}
        append_event(session, run, "run.queued", {"stage": "intake", "mode": configuration["mode"]})
        enqueue(session, run)
        session.flush()
        result = run_view(session, run)
        command_commit(session, request, owner, body.command_id, "start", result, resource_id=run.id, meeting_id=meeting_id, status_code=202)
        return result
