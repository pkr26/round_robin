"""Deterministic partial comparison: no invented preference weights or probabilities."""
from decimal import Decimal, localcontext

#: The results that meet a hard requirement when they are supported and undisputed: a pass, or a requirement that does
#: not apply to the option. Readiness counts both (reports/readiness.py; requirements_assessed in orchestration/reporting.py
#: build_report), and so does the cost ranking: an option that a requirement does not apply to is ranked with the options
#: that pass it (calculation-readiness-8; docs/adr/0017).
SATISFIED_RESULTS = frozenset({"pass", "not_applicable"})


def _excerpt(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def cost_comparison(required_ids, comparisons):
    """Evaluate each option once, then rank the options that meet every hard requirement on one cost frontier.

    An option with a supported, undisputed failure is failed. An option whose total is incomplete, or that lacks a
    supported, undisputed pass or not-applicable result for any hard requirement, is unresolved. The others are ranked
    together by their exact totals, whichever requirements apply to each. comparison_data (orchestration/reporting.py)
    costs every option of a report in the brief's currency over its horizon, so ranked options on another basis are an
    error, never a ranking.
    """
    ranked, unresolved, failed = [], [], []
    for item in comparisons:
        identity = item["option_id"]
        results = item["constraint_results"]
        if any(result["requirement_id"] in required_ids and result["result"] == "fail" and result.get("basis_refs")
               and not result.get("disputed") for result in results):
            failed.append(identity)
            continue
        if (item["total"] is None or item["missing_components"]
                or {result["requirement_id"] for result in results} != required_ids
                or any(result["result"] not in SATISFIED_RESULTS or result.get("disputed") or not result.get("basis_refs") for result in results)):
            unresolved.append(identity)
            continue
        ranked.append(item)
    if len({(item.get("currency"), item.get("horizon_months")) for item in ranked}) > 1:
        raise ValueError("Ranked options must share one currency and horizon")
    lowest = min((Decimal(item["total"]) for item in ranked), default=None)
    frontier = [item["option_id"] for item in ranked if Decimal(item["total"]) == lowest]
    dominated = [item["option_id"] for item in ranked if Decimal(item["total"]) != lowest]
    blocker = "unresolved_options" if unresolved else "all_options_failed" if failed and not ranked else None
    return {"cost_frontier_option_ids": sorted(frontier), "dominated_option_ids": sorted(dominated),
            "unresolved_option_ids": sorted(unresolved), "failed_option_ids": sorted(failed),
            "tied_lowest_cost_option_ids": sorted(frontier) if not blocker and len(frontier) > 1 else [],
            "cost_comparison_blocker": blocker}


def comparable_cost_leaders(required_ids, comparisons):
    comparison = cost_comparison(required_ids, comparisons)
    return [] if comparison["cost_comparison_blocker"] else comparison["cost_frontier_option_ids"]


def comparison_blocker_note(insights, comparisons):
    blocker = insights.get("cost_comparison_blocker")
    if blocker is None:
        return None
    if blocker == "unresolved_options":
        identities = insights["unresolved_option_ids"]
        message = "Comparable costs or hard-requirement evidence remain unresolved for"
    elif blocker == "all_options_failed":
        identities = insights["failed_option_ids"]
        message = "Every considered option has a documented hard-requirement failure"
    else:
        # different_applicability: a report published under a policy earlier than comparable_cost_choices_v4 can carry it,
        # and a saved report is rendered as it was published (docs/adr/0012).
        identities = insights["cost_frontier_option_ids"] + insights["dominated_option_ids"]
        message = "A common cost ranking is unavailable because different hard requirements apply to these options"
    labels = sorted(item["label"] for item in comparisons if item["option_id"] in identities)
    return message + ": " + ", ".join(labels) + "."


def _names(labels):
    shown = [_excerpt(label, 80) for label in sorted(labels, key=lambda label: (label.casefold(), label))]
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def applicability_note(brief, comparisons, insights):
    """The scope of a cost ranking whose options differ in which hard requirements apply to them, or None.

    It takes the place of the former different_applicability blocker (calculation-readiness-8): for each hard requirement
    that does not apply to some of the ranked options but does apply to the others, it names the options it does not apply
    to, and says that such a requirement counts as met.
    """
    ranked = {*insights["cost_frontier_option_ids"], *insights["dominated_option_ids"]}
    rows = [row for row in comparisons if row["option_id"] in ranked]
    scopes = []
    for requirement in brief.hard_requirements:
        exempt = [row["label"] for row in rows if any(result["requirement_id"] == requirement.id and result["result"] == "not_applicable"
                                                      for result in row["constraint_results"])]
        if exempt and len(exempt) < len(rows):
            scopes.append(f"“{_excerpt(requirement.description, 120)}” does not apply to {_names(exempt)}")
    if not scopes:
        return None
    return ("Cost ranking scope: " + "; ".join(scopes) + ". A requirement that does not apply to an option counts as met for the "
            "cost ranking, as it does for readiness.")


def decision_insights(brief, comparisons):
    ranking = cost_comparison({requirement.id for requirement in brief.hard_requirements}, comparisons)
    sensitivity = []
    with localcontext() as context:
        context.prec = 64
        for item in comparisons:
            if item["total"] is None:
                continue
            for requirement in brief.hard_requirements:
                if requirement.metric != "total_cost" or requirement.threshold is None:
                    continue
                total, threshold = Decimal(item["total"]), Decimal(requirement.threshold)
                margin = total - threshold if requirement.operator == "gte" else threshold - total
                if requirement.operator == "eq" and margin > 0:
                    margin = -margin
                sensitivity.append({"option_id": item["option_id"], "requirement_id": requirement.id, "threshold": requirement.threshold,
                    "total": item["total"], "margin": format(margin, "f"), "unit": brief.currency,
                    "scope": f"Signed margin for {requirement.operator} using supplied costs; not a probability or forecast."})
    return {**ranking, "sensitivity": sensitivity, "preference_order": [item.id for item in sorted(brief.preferences, key=lambda item: item.rank)],
        "limitations": ["Cost frontier compares the complete supplied totals of the options that meet every hard requirement, where a "
                        "requirement assessed as not applicable to an option counts as met; it is not an overall utility ranking.",
            "Preference ranks are ordinal. No cardinal weights, probability of correctness, or trade-off scores were invented."]}
