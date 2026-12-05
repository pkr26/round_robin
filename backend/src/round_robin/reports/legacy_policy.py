"""Frozen V1 read checks for unsigned reports saved before content verification."""
import hashlib
from decimal import Decimal

from round_robin.schemas.reports import EssentialDependency, OptionComparison, Readiness, ReviewCoverage


def derive_readiness(*, selected_option_id: str | None, comparison: list[OptionComparison], dependencies: list[EssentialDependency], coverage: ReviewCoverage, required_requirement_ids: set[str]) -> tuple[Readiness | None, list[str]]:
    if not coverage.synthesis_valid:
        return None, ["No valid synthesis exists; recommendation and readiness are unavailable."]
    if comparison and all(any(result.result == "fail" and result.basis_refs and not result.disputed and result.requirement_id in required_requirement_ids for result in option.constraint_results) for option in comparison):
        return "no_feasible_option", ["Every considered option fails a hard requirement within its stated evidence or supplied-input scope; this is not independent supplier certification."]
    selected = next((option for option in comparison if option.option_id == selected_option_id), None)
    if selected is None or any(result.result == "fail" for result in selected.constraint_results):
        return "insufficient_evidence", ["No defensible preferred option with a feasibility basis has been established."]
    reasons = []
    if coverage.unresolved_critical_defect:
        reasons.append("The audit retains an unresolved critical defect.")
    if not coverage.audit_succeeded or not coverage.auditor or not coverage.synthesizer or coverage.auditor == coverage.synthesizer:
        reasons.append("A successful auditor distinct from the synthesizer is required.")
    if len(set(coverage.proposal_providers)) < 2:
        reasons.append("Fewer than two distinct validated proposals are available.")
    assessed_requirements = {result.requirement_id for result in selected.constraint_results}
    if required_requirement_ids - assessed_requirements:
        reasons.append("Required hard-requirement assessments are missing.")
    for result in selected.constraint_results:
        if result.result == "unknown" or result.disputed:
            reasons.append(f"A selected-option hard requirement remains unknown: {result.reason}")
        elif result.requirement_id in required_requirement_ids and not result.basis_refs:
            reasons.append(f"A selected-option hard requirement lacks a supporting reference: {result.reason}")
    for dependency in dependencies:
        if dependency.status != "supported" or not dependency.accepted_scoped_support or not dependency.reference_ids:
            reasons.append(f"Essential dependency remains {dependency.status}: {dependency.description}")
    if reasons:
        return "conditional", reasons
    return "ready_to_choose", ["The selected option passes applicable requirements under the stated evidence or owner-attestation scope, with accepted dependencies and a distinct audit. This does not certify real-world truth."]


def cost_comparison(required_ids, comparisons):
    """Evaluate each option once, then compare exact totals within compatible groups."""
    groups, unresolved, failed = {}, [], []
    for item in comparisons:
        identity = item["option_id"]
        results = item["constraint_results"]
        if any(result["requirement_id"] in required_ids and result["result"] == "fail" and result.get("basis_refs")
               and not result.get("disputed") for result in results):
            failed.append(identity)
            continue
        if (item["total"] is None or item["missing_components"]
                or {result["requirement_id"] for result in results} != required_ids
                or any(result["result"] not in {"pass", "not_applicable"} or result.get("disputed") or not result.get("basis_refs") for result in results)):
            unresolved.append(identity)
            continue
        applicable = frozenset(result["requirement_id"] for result in results if result["result"] == "pass")
        group = (item.get("currency"), item.get("horizon_months"), applicable)
        groups.setdefault(group, []).append((identity, Decimal(item["total"])))
    frontier, dominated = [], []
    for alternatives in groups.values():
        lowest = min(amount for _, amount in alternatives)
        for identity, amount in alternatives:
            (frontier if amount == lowest else dominated).append(identity)
    blocker = None
    if unresolved:
        blocker = "unresolved_options"
    elif len({group[:2] for group in groups}) > 1:
        blocker = "different_cost_basis"
    elif len(groups) > 1:
        blocker = "different_applicability"
    elif failed and not groups:
        blocker = "all_options_failed"
    return {"cost_frontier_option_ids": sorted(frontier), "dominated_option_ids": sorted(dominated),
            "unresolved_option_ids": sorted(unresolved), "failed_option_ids": sorted(failed),
            "tied_lowest_cost_option_ids": sorted(frontier) if not blocker and len(frontier) > 1 else [],
            "cost_comparison_blocker": blocker}


def _issue_id(run_id, step_id, origin, alias):
    return "objection_" + hashlib.sha256(f"{run_id}:{step_id}:{origin}:{alias}".encode()).hexdigest()[:48]


def openings(run, step, output):
    for value in output.get("objections", []):
        yield {**value, "id": value.get("id") or _issue_id(run.id, step.id, "structured", value["alias"]), "origin": "structured"}
    for origin, severity, values in (("critical_defect", "critical", output.get("critical_defects", [])), ("dissent", "minor", output.get("dissent", []))):
        for index, concern in enumerate(dict.fromkeys(values)):
            yield {"id": _issue_id(run.id, step.id, origin, str(index)), "concern": concern, "severity": severity, "origin": origin}
