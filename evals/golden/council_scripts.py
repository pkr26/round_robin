"""The scripts of a golden case's council seats: what its oracle takes as true, and its wrong seat's pick and claims
(decision-quality.md 2.1), in the handles of the case's Frame and evidence pack.

``golden_scripts(case, frame, pack, day)`` gives both, on the valuation day ``day``. The pack may hold the case's passages as
uploads, as in backend/tests/council, or none, as in the council arm, which uploads no files (council_arm.py): a cell whose
passage the pack lacks is then stated with no evidence.
"""

from __future__ import annotations

from round_robin.deliberation.eliminate import cost_checks
from round_robin.deliberation.scripts import Reading, Script, Truth
from round_robin.domain.frame import DEFER, Budget, Deadline

#: For each cell a golden brief states (Case.stated), words of the owner's fact that states it; that fact is the cell's
#: evidence.
STATED = {
    ("A2", "status_quo", "requirement_goal"): "does not meet our goal",
    ("C1", "candidate_a", "requirement_square"): "could not connect to Square",
    ("C2", "candidate_a", "requirement_square"): "could not connect to Square",
    ("C3", "candidate_a", "requirement_multisite"): "tested with our two shops",
    ("C3", "candidate_b", "requirement_multisite"): "tested with our two shops",
    ("I1", "candidate_a", "requirement_offline"): "CloudPOS stops taking card payments",
    ("I1", "candidate_b", "requirement_offline"): "LocalPOS queues them offline",
    ("I2", "candidate_a", "requirement_lead"): "Supplier A quoted 30 days",
    ("I2", "candidate_b", "requirement_lead"): "Supplier B quoted 10 days",
    ("I3", "candidate_a", "deadline"): "LabelPro quoted an 8-week lead time",
    ("I3", "candidate_b", "deadline"): "TagMaster can be live within 2 weeks",
    ("K3", "candidate_a", "requirement_open"): "Contractor A works after hours",
    ("K3", "candidate_b", "requirement_open"): "Contractor B works after hours",
    ("K3", "status_quo", "requirement_open"): "The damaged shelving stays in use",
    ("K3", "candidate_a", "deadline"): "confirmed by phone",
    ("K3", "candidate_b", "deadline"): "confirmed by phone",
}


def handles(case) -> dict[str, str]:
    """Each of the brief's option IDs to its Frame handle (frame_from_brief numbers them in the brief's order)."""
    return {item["id"]: f"O{index}" for index, item in enumerate(case.brief["options"], 1)}


def criteria(case, frame) -> dict[str, str]:
    """Each truth key of the brief ('deadline' or a requirement's ID) to its criterion's handle."""
    found = {}
    for item in frame.criteria:
        if isinstance(item.limit, Deadline):
            found["deadline"] = item.id
            continue
        for requirement in case.brief["hard_requirements"]:
            if requirement["description"] == item.label and requirement["metric"] != "total_cost":
                found[requirement["id"]] = item.id
    return found


def oracle_top(case) -> str:
    """The case's oracle choice as a handle: its ideal, its oracle pick, or DEFER when it recommends nothing yet."""
    pick = case.ideal if case.oracle_pick == "ideal" else case.oracle_pick
    return handles(case)[pick] if pick is not None else DEFER


def wrong_top(case) -> str:
    """The wrong seat's scripted top: the case's wrong pick, or the oracle's choice when the case scripts none."""
    return handles(case)[case.wrong_pick] if case.wrong_pick is not None else oracle_top(case)


def _evidence(case, pack, option: str, key: str, verdict: str) -> tuple[str, ...]:
    if verdict == "unknown":
        return ()
    phrase = STATED.get((case.id, option, key))
    if phrase is not None:
        found = [item.handle for item in pack.items if item.origin == "owner_fact" and phrase in item.text]
        assert len(found) == 1, (case.id, option, key, found)
        return tuple(found)
    bound = handles(case)[option]
    return tuple(item.handle for item in pack.items if item.origin == "upload" and item.party == bound)


def _budget(frame, pack, day) -> list[Reading]:
    budget = next((item for item in frame.criteria if isinstance(item.limit, Budget)), None)
    if budget is None:
        return []
    found = []
    for option, check in cost_checks(frame, day).items():
        calculation = next(item.handle for item in pack.items if item.origin == "calculation" and item.title.startswith(f"{option} "))
        verdict = check.status if check.status in ("pass", "fail") else "unknown"
        found.append(Reading(option, budget.id, verdict, (calculation,), verdict == "fail"))
    return found


def golden_truth(case, frame, pack, day) -> Truth:
    """The case's truth as the oracle knows it: its choice first, each truth cell with the oracle's verdict (an oracle claim
    or the truth) and the passage or owner's fact that settles it, and each priced option's budget as the calculator
    settles it on ``day``, citing the option's calculation."""
    keys, options = criteria(case, frame), handles(case)
    readings = _budget(frame, pack, day)
    for (option, key), truth in sorted(case.truth.items()):
        verdict = case.oracle_claims.get((option, key), truth)
        readings.append(Reading(options[option], keys[key], verdict, _evidence(case, pack, option, key, verdict), verdict == "fail"))
    return Truth((oracle_top(case),), tuple(readings))


def golden_scripts(case, frame, pack, day) -> tuple[Script, Script]:
    """The oracle's script and the wrong seat's: the case's wrong pick first and its wrong claims (decision-quality.md 2.1)."""
    truth, keys, options = golden_truth(case, frame, pack, day), criteria(case, frame), handles(case)
    claims = tuple(Reading(options[option], keys[key], verdict, (), True) for (option, key), verdict in sorted(case.wrong_claims.items()))
    pick = options[case.wrong_pick] if case.wrong_pick is not None else None
    return Script("oracle", truth), Script("wrong_pick", truth, pick=pick, claims=claims)
