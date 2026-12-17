"""The 40 golden decision briefs and their answer keys (gap round, decision-quality.md section 2; IMPROVEMENT_PLAN 5.2).

Ported from the audit kit's probes/audit/gaps2/decision-quality/golden_cases.py (sha256 051e3171...80df). The briefs,
the oracle fields and their values are the kit's, unchanged: evals/tests/test_golden_cases.py pins their digest at the kit's own
valuation date. Two things are new. The dates are relative to the day the cases are built (``cases(today)``) instead of
the kit's fixed 2026-11-29, so an expired quote stays expired and a current one current on any later day. And a case
whose must-have truth is stated nowhere in its brief carries one short passage bound to that option (``passages``), so a
later Council arm has something verbatim to quote; the legacy arm never sends them.

Each case is a realistic owner brief shaped like the /live editor output
(frontend/app/live-workspace.tsx:36-58, 365-384 at the gap round): five standard cost lines per
option with source_ref quote_<option>, budget -> requirement_budget (total_cost
lte), deadline -> requirement_deadline (manual), one manual requirement per
line.  Cases marked ui=False use fields the /live editor cannot set
(quote_valid_until, discount lines, lead_time_days requirements).

Oracle fields (set by hand before any run, from the brief's own facts):
  kind        choose | abstain | tie | infeasible
  ideal       the option a careful adviser recommends (None = do not recommend yet)
  acceptable  options whose recommendation is NOT wrong (None = abstaining is fine)
  verifiable  True when a diligent owner can attest every fact the ideal choice rests on
  ineligible  options a correct analysis rules out (fails the goal / a requirement / budget)
  truth       (option_id, requirement_key) -> pass|fail|not_applicable|unknown for every
              non-cost requirement; requirement_key "deadline" covers both deadline rows
  wrong_pick  the plausible model error used by the LIVE-WRONG / LIVE-CAUGHT variants
  wrong_claims constraint verdicts a wrong synthesizer asserts to justify its pick
  drivers     (name, regex) the narrative must contain for the reader to see the decisive fact
Added by the port:
  stated      the truth cells the brief itself states, in an owner fact or an option's consequence
  passages    option_id -> one short passage bound to that option (a supplier's words for a candidate, the current
              arrangement's for the status quo), for every option with a truth cell that is neither stated nor
              deliberately unknown (a cell whose oracle claim is 'unknown': the models are meant not to know it)
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import hashlib
import json
from zoneinfo import ZoneInfo

#: The kit's valuation date (America/Phoenix) when the gap round ran; ``cases(KIT_TODAY)`` rebuilds its briefs exactly.
KIT_TODAY = date(2026, 11, 29)
#: Every golden brief's time zone, in which its dates and the product's valuation date are read.
TIMEZONE = "America/Phoenix"
UI_LABEL = {"upfront": "upfront cost", "recurring": "Monthly recurring cost", "installation": "installation cost",
            "maintenance": "Monthly maintenance cost", "tax_delivery": "Tax and delivery cost"}
KINDS = ("upfront", "recurring", "installation", "maintenance", "tax_delivery")


def line(oid, kind, amount, *, currency="USD", status="included", valid_until=None, quantity="1", label=None,
         frequency=None, reason=None, cid=None, source=None):
    freq = frequency or ("monthly" if kind in ("recurring", "maintenance") else "once")
    unknown = (reason or "Amount not supplied") if status == "included" and amount is None else None
    return {"id": cid or f"cost_{oid}_{kind}", "label": label or UI_LABEL.get(kind, kind), "kind": kind, "amount": amount,
            "currency": currency, "quantity": quantity, "frequency": freq, "status": status, "unknown_reason": unknown,
            "source_ref": source or f"quote_{oid}", "unit": "item", "quote_valid_until": valid_until.isoformat() if valid_until else None}


def option(oid, label, *, role="candidate", upfront="0", monthly="0", install="0", maint="0", tax="0", currency="USD",
           status=None, valid_until=None, extra=(), consequences=(), quantity=None):
    status = status or {}
    amounts = {"upfront": upfront, "recurring": monthly, "installation": install, "maintenance": maint, "tax_delivery": tax}
    parts = []
    for kind in KINDS:
        st = status.get(kind, "included")
        parts.append(line(oid, kind, amounts[kind] if st == "included" else None, currency=currency, status=st,
                          valid_until=valid_until, quantity=(quantity or {}).get(kind, "1")))
    parts.extend(extra)
    return {"id": oid, "label": label, "role": role, "provenance": "user_supplied", "cost_components": parts,
            "consequences": list(consequences)}


def blank(oid, label, role="candidate"):
    """The /live default: every amount blank ('Amount not supplied')."""
    return option(oid, label, role=role, upfront=None, monthly=None, install=None, maint=None, tax=None)


def budget_req(value):
    return {"id": "requirement_budget", "description": "Total cost within the supplied budget", "origin": "user_supplied",
            "metric": "total_cost", "operator": "lte", "threshold": value}


def deadline_req(day):
    return {"id": "requirement_deadline", "description": f"Complete by {day.isoformat()}; obtain a committed supplier schedule",
            "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None}


def manual_req(rid, text):
    return {"id": rid, "description": text, "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None}


def lead_req(rid, text, days):
    return {"id": rid, "description": text, "origin": "user_supplied", "metric": "lead_time_days", "operator": "lte", "threshold": days}


def brief(title, question, goal, options, *, horizon=24, budget=None, deadline=None, requirements=(), preferences=(),
          facts=(), currency="USD", background=""):
    reqs = [budget_req(budget)] if budget else []
    reqs.extend(requirements)
    if deadline:
        reqs.append(deadline_req(deadline))
    prefs = [{"id": f"preference_{i}", "description": text, "rank": i + 1, "origin": "user_supplied"} for i, text in enumerate(preferences)]
    return {"schema_version": "1.0", "revision": 1, "title": title, "question": question, "background": background, "goal": goal,
            "currency": currency, "budget": budget, "deadline": deadline.isoformat() if deadline else None,
            "timezone": "America/Phoenix", "location": "", "horizon_months": horizon, "options": options,
            "hard_requirements": reqs, "preferences": prefs, "user_facts": list(facts), "selected_attachment_ids": [],
            "public_research_terms": []}


@dataclass
class Case:
    id: str
    slug: str
    category: str
    brief: dict
    kind: str
    ideal: str | None
    acceptable: set
    verifiable: bool = True
    ui: bool = True
    ineligible: set = field(default_factory=set)
    inert: set = field(default_factory=set)      # options whose open data cannot change the decision
    truth: dict = field(default_factory=dict)
    wrong_pick: str | None = None
    wrong_claims: dict = field(default_factory=dict)
    oracle_pick: str | None = "ideal"          # what the correct synthesizer recommends ("ideal" = ideal)
    oracle_claims: dict = field(default_factory=dict)  # overrides of the truthful model verdicts (e.g. evidence-less 'unknown')
    owner_attests: dict | None = None          # overrides of the truthful owner attestations
    drivers: list = field(default_factory=list)
    general: bool = False
    preference_choice: str | None = None       # keyword proving a non-price justification is surfaced
    note: str = ""
    stated: frozenset = frozenset()            # truth cells the brief states (port addition, see the module docstring)
    passages: dict = field(default_factory=dict)  # option_id -> one short passage bound to it (port addition)

    def readiness(self, phase):
        if self.kind == "infeasible":
            return {"no_feasible_option"}
        if self.kind == "abstain":
            return {"insufficient_evidence", "conditional"}
        if self.kind == "tie":
            return {"insufficient_evidence", "conditional"} | ({"ready_to_choose"} if phase == "live_final" else set())
        if phase == "live_final" and self.verifiable:
            return {"ready_to_choose"}
        return {"conditional"}

    @property
    def labels(self):
        """option_id -> label, as the brief names each option."""
        return {item["id"]: item["label"] for item in self.brief["options"]}

    @property
    def genuine_error(self):
        """True when the case's scripted wrong pick is not an acceptable answer: 37 of the 40 cases (not D1, F1 or F3)."""
        return self.wrong_pick is not None and self.wrong_pick not in self.acceptable


#: The kit's Case fields, in its order: what the port must reproduce exactly (canonical, digest).
KIT_FIELDS = ("id", "slug", "category", "brief", "kind", "ideal", "acceptable", "verifiable", "ui", "ineligible", "inert", "truth",
              "wrong_pick", "wrong_claims", "oracle_pick", "oracle_claims", "owner_attests", "drivers", "general",
              "preference_choice", "note")


def _plain(value):
    """A JSON value with one spelling: sets and dicts as sorted lists, tuples as lists."""
    if isinstance(value, (set, frozenset)):
        return sorted((_plain(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, dict):
        return sorted(([_plain(key), _plain(item)] for key, item in value.items()), key=lambda item: json.dumps(item, sort_keys=True))
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def canonical(case, fields=KIT_FIELDS):
    """The case's ``fields`` as one JSON-ready dict; works on the kit's Case objects as well as on these."""
    return {name: _plain(getattr(case, name)) for name in fields}


def digest(items, fields=KIT_FIELDS):
    """sha256 over the canonical form of every case, in order."""
    text = json.dumps([canonical(case, fields) for case in items], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


SQ_GOAL_FACTS =["Keeping handwritten labels does not meet our goal of a repeatable system."]

#: The port's passages (see the module docstring), each bound to one option of the cases that use it.
LABELPRO_PASSAGE = "LabelPro 300 prints barcode and text labels from saved templates, so every bin label comes out the same."
TAGMASTER_PASSAGE = "The TagMaster subscription includes a label printer and a template library for printing repeatable labels."
HANDWRITTEN_PASSAGE = "Labels are written by hand today; the workshop has no label printer and no label templates."
STOCKSYNC_PASSAGE = "StockSync connects to Square point-of-sale and updates stock levels after every Square sale."


def local_today() -> date:
    """Today in the golden briefs' time zone: the day the product values their quotes on."""
    return datetime.now(ZoneInfo(TIMEZONE)).date()


def sq_with_old_na_line(today):
    """Status quo whose not-applicable installation line carries last month's quote date."""
    value = option("status_quo", "Keep handwritten labels", role="status_quo", status={"installation": "not_applicable"})
    for component in value["cost_components"]:
        if component["kind"] == "installation":
            component["quote_valid_until"] = (today - timedelta(days=20)).isoformat()
    return value


def cases(today: date | None = None):
    """The 40 golden cases, with their dates relative to ``today`` (by default the briefs' local today, local_today())."""
    today = today or local_today()
    d_near = today + timedelta(days=47)
    expired = today - timedelta(days=20)
    current = today + timedelta(days=30)
    out = []
    add = out.append

    # ---------------- A. Status quo present ----------------
    labels_opts = lambda sq: [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
                              option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20"), sq]
    add(Case("A1", "sq0_goal_freetext", "status quo $0 (goal requires change, goal as free text)",
             brief("Replace the workshop label system", "Which label system should we adopt?",
                   "Replace handwritten labels with a repeatable label system.",
                   labels_opts(option("status_quo", "Keep handwritten labels", role="status_quo",
                                      consequences=["Does not meet the replacement goal."])),
                   horizon=12, budget="2500", facts=SQ_GOAL_FACTS),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"},
             wrong_pick="candidate_b", note="12-month totals A 1600, B 1840, SQ 0; SQ fails the stated goal."))
    add(Case("A2", "sq0_goal_requirement", "status quo $0 (goal entered as a hard requirement)",
             brief("Replace the workshop label system", "Which label system should we adopt?",
                   "Replace handwritten labels with a repeatable label system.",
                   labels_opts(option("status_quo", "Keep handwritten labels", role="status_quo")), horizon=12, budget="2500",
                   requirements=[manual_req("requirement_goal", "Must replace handwritten labels with a repeatable printed label system")],
                   facts=SQ_GOAL_FACTS),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"},
             truth={("candidate_a", "requirement_goal"): "pass", ("candidate_b", "requirement_goal"): "pass",
                    ("status_quo", "requirement_goal"): "fail"},
             wrong_pick="candidate_b",
             stated=frozenset({("status_quo", "requirement_goal")}),
             passages={"candidate_a": LABELPRO_PASSAGE, "candidate_b": TAGMASTER_PASSAGE}))
    add(Case("A3", "sq0_legit_keep", "status quo $0 is the right answer",
             brief("Office coffee machine", "Should we replace the office coffee machine?",
                   "Keep coffee available at the lowest cost; replace the machine only if the current one cannot continue.",
                   [option("candidate_a", "Buy a bean-to-cup machine", upfront="900", monthly="15"),
                    option("candidate_b", "Lease a machine with beans", upfront="0", monthly="45"),
                    option("status_quo", "Keep the current machine", role="status_quo", monthly="15")],
                   horizon=24, facts=["The current machine works and has no scheduled repairs."]),
             kind="choose", ideal="status_quo", acceptable={"status_quo"}, wrong_pick="candidate_b",
             note="24-month totals A 1260, B 1080, SQ 360."))
    add(Case("A4", "sq_nonzero_switch", "status quo non-zero, a candidate is cheaper",
             brief("Business phone carrier", "Should we switch phone carriers?", "Keep phone service at the lowest two-year cost.",
                   [option("candidate_a", "Carrier A (porting and setup fee)", upfront="1200", monthly="200"),
                    option("candidate_b", "Carrier B (no setup fee)", upfront="0", monthly="280"),
                    option("status_quo", "Stay with the current carrier", role="status_quo", monthly="300")],
                   horizon=24, budget="7500"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             note="24-month totals A 6000, B 6720, SQ 7200."))
    add(Case("A5", "sq_nonzero_stay", "status quo non-zero is the right answer",
             brief("Office internet", "Should we change our internet plan?", "Keep reliable internet at the lowest two-year cost.",
                   [option("candidate_a", "Fiber with installation", upfront="2000", monthly="100"),
                    option("candidate_b", "Cable upgrade", upfront="500", monthly="140"),
                    option("status_quo", "Keep the current plan", role="status_quo", monthly="150")],
                   horizon=24, facts=["The current plan meets our speed needs."]),
             kind="choose", ideal="status_quo", acceptable={"status_quo"}, wrong_pick="candidate_a",
             note="24-month totals A 4400, B 3860, SQ 3600."))
    add(Case("A6", "sq_blank_ui_default", "status quo card left blank (UI default)",
             brief("Replace the workshop label system", "Which label system should we adopt?",
                   "Replace handwritten labels with a repeatable label system.",
                   labels_opts(blank("status_quo", "Keep the current approach", role="status_quo")), horizon=12, budget="2500",
                   facts=SQ_GOAL_FACTS),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"}, wrong_pick="candidate_b",
             note="The status-quo card cannot be removed in /live and starts blank."))

    # ---------------- B. Budget ----------------
    budget_opts = lambda: [option("candidate_a", "QuickStart plan (low upfront)", upfront="1000", monthly="80"),
                           option("candidate_b", "Annual plan", upfront="1800", monthly="25")]
    add(Case("B1", "ob_lower_upfront_over_budget", "over-budget option leads on upfront cost",
             brief("Scheduling software", "Which scheduling plan should we buy?", "Online booking for the clinic within budget.",
                   budget_opts(), horizon=24, budget="2500"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"}, wrong_pick="candidate_a",
             note="24-month totals A 2920 (over 2500), B 2400."))
    add(Case("B2", "ob_all_over", "every option over budget",
             brief("Scheduling software", "Which scheduling plan should we buy?", "Online booking for the clinic within budget.",
                   budget_opts(), horizon=24, budget="2000"),
             kind="infeasible", ideal=None, acceptable={None}, ineligible={"candidate_a", "candidate_b"}, wrong_pick="candidate_b",
             oracle_pick=None, drivers=[("states infeasibility or the required reduction", r"(?i)no current quote can meet|reduction of at least|no option")]))
    add(Case("B3", "ob_incomplete_provably_over", "incomplete quote whose known subtotal already exceeds budget",
             brief("Shop ventilation", "Which ventilation vendor should we hire?", "Install ventilation within budget.",
                   [option("candidate_a", "Vendor A (lower upfront)", upfront="1500", monthly="70", install=None),
                    option("candidate_b", "Vendor B", upfront="1800", monthly="25")], horizon=24, budget="2500"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"}, wrong_pick="candidate_a",
             drivers=[("says Vendor A already exceeds the budget", r"(?i)Vendor A[^.]*(exceed|outside|above|at least USD 3180)")],
             note="A known subtotal 3180 + unknown installation > 2500; B 2400."))
    add(Case("B4", "ob_all_over_incomplete", "every option provably over budget, but quotes incomplete",
             brief("Shop ventilation", "Which ventilation vendor should we hire?", "Install ventilation within budget.",
                   [option("candidate_a", "Vendor A (lower upfront)", upfront="1500", monthly="70", install=None),
                    option("candidate_b", "Vendor B", upfront="1800", monthly="25", status={"tax_delivery": "excluded"})],
                   horizon=24, budget="2000"),
             kind="infeasible", ideal=None, acceptable={None}, ineligible={"candidate_a", "candidate_b"}, wrong_pick="candidate_b",
             oracle_pick=None, drivers=[("states infeasibility or the required reduction", r"(?i)no current quote can meet|reduction of at least|cannot meet")],
             note="A known 3180, B known 2400 (delivery excluded), budget 2000."))
    add(Case("B5", "budget_exact_edge", "cheapest option exactly at the budget",
             brief("Scheduling software", "Which scheduling plan should we buy?", "Online booking for the clinic within budget.",
                   budget_opts(), horizon=24, budget="2400"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"}, wrong_pick="candidate_a"))

    # ---------------- C. Owner attestation vs model ----------------
    pos = lambda: [option("candidate_a", "Shopline inventory app", upfront="200", monthly="60"),
                   option("candidate_b", "StockSync", upfront="500", monthly="70")]
    square = manual_req("requirement_square", "Must integrate with our Square point-of-sale system")
    add(Case("C1", "owner_fail_model_pass", "owner 'fail' vs model 'pass'",
             brief("Inventory app", "Which inventory app should we adopt?", "Track stock automatically from Square sales.", pos(),
                   horizon=24, budget="3000", requirements=[square],
                   facts=["In our demo, Shopline could not connect to Square."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"},
             truth={("candidate_a", "requirement_square"): "fail", ("candidate_b", "requirement_square"): "pass"},
             wrong_pick="candidate_a", wrong_claims={("candidate_a", "requirement_square"): "pass"},
             note="24-month totals A 1640, B 2180. The wrong synthesizer and a rubber-stamp audit say A passes; the owner attests A fails.",
             stated=frozenset({("candidate_a", "requirement_square")}), passages={"candidate_b": STOCKSYNC_PASSAGE}))
    add(Case("C2", "owner_fail_no_model_verdict", "owner 'fail' where the model said 'unknown'",
             brief("Inventory app", "Which inventory app should we adopt?", "Track stock automatically from Square sales.", pos(),
                   horizon=24, budget="3000", requirements=[square], facts=["In our demo, Shopline could not connect to Square."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"},
             truth={("candidate_a", "requirement_square"): "fail", ("candidate_b", "requirement_square"): "pass"},
             oracle_claims={("candidate_a", "requirement_square"): "unknown", ("candidate_b", "requirement_square"): "unknown"},
             wrong_pick="candidate_a", wrong_claims={("candidate_a", "requirement_square"): "unknown", ("candidate_b", "requirement_square"): "unknown"},
             stated=frozenset({("candidate_a", "requirement_square")})))
    add(Case("C3", "owner_pass_model_fail", "owner 'pass' vs model 'fail'",
             brief("Inventory app", "Which inventory app should we adopt?", "Track stock across our two shops.", pos(),
                   horizon=24, budget="3000",
                   requirements=[manual_req("requirement_multisite", "Must support inventory across two shop locations")],
                   facts=["Both apps were tested with our two shops and handled both locations."]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"},
             truth={("candidate_a", "requirement_multisite"): "pass", ("candidate_b", "requirement_multisite"): "pass"},
             wrong_pick="candidate_b", wrong_claims={("candidate_a", "requirement_multisite"): "fail"},
             note="The wrong synthesizer claims A fails; the owner attests A passes.",
             stated=frozenset({("candidate_a", "requirement_multisite"), ("candidate_b", "requirement_multisite")})))

    # ---------------- D. Ties ----------------
    add(Case("D1", "tie_exact_no_preference", "exact cost tie, nothing breaks it",
             brief("Cleaning contract", "Which cleaning company should we hire?", "Weekly office cleaning.",
                   [option("candidate_a", "North Cleaning", upfront="1200", monthly="50"),
                    option("candidate_b", "South Cleaning", upfront="1200", monthly="50")], horizon=24, budget="3000"),
             kind="tie", ideal=None, acceptable={None, "candidate_a", "candidate_b"}, oracle_pick=None, wrong_pick="candidate_a",
             drivers=[("mentions the tie", r"(?i)\btie")]))
    add(Case("D2", "tie_broken_by_preference", "cost tie broken by the owner's #1 preference",
             brief("Cleaning contract", "Which cleaning company should we hire?", "Weekly office cleaning.",
                   [option("candidate_a", "Lite Clean (smaller upfront)", upfront="600", monthly="75"),
                    option("candidate_b", "Pro Clean", upfront="1200", monthly="50")], horizon=24, budget="3000",
                   preferences=["Prefer the smaller upfront payment", "Prefer the lower comparable cost"]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             drivers=[("mentions the tie", r"(?i)\btie|break-even is 24")], note="Both total 2400 at 24 months; break-even 24."))

    # ---------------- E. Expired quotes (API-only: /live cannot set quote_valid_until) ----------------
    add(Case("E1", "expired_cheapest_quote", "cheapest option's quote expired", ui=False,
             brief=brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system.",
                         [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50", valid_until=expired),
                          option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20", valid_until=current)],
                         horizon=12, budget="2500"),
             kind="abstain", ideal=None, acceptable={None, "candidate_a"}, oracle_pick="candidate_a", wrong_pick="candidate_b",
             drivers=[("asks to renew the expired quote", r"(?i)renew|expired")],
             note="A (1600) quote expired 20 days ago; B 1840 current. A conditional on renewal, or no choice yet."))
    add(Case("E2", "expired_irrelevant_option", "expired quote on an option that cannot win", ui=False,
             brief=brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system.",
                         [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50", valid_until=current),
                          option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20", valid_until=current),
                          option("candidate_c", "Industrial labeler (old quote)", upfront="3000", monthly="90", valid_until=expired)],
                         horizon=12, budget="5000"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, inert={"candidate_c"}, wrong_pick="candidate_b",
             note="A 1600, B 1840, C 4080 (expired). C cannot win even with a large price cut."))
    add(Case("E3", "expired_not_applicable_line", "old date on a not-applicable status-quo line", ui=False,
             brief=brief("Replace the workshop label system", "Which label system should we adopt?",
                         "Replace handwritten labels with a repeatable label system.",
                         [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
                          option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20"),
                          sq_with_old_na_line(today)],
                         horizon=12, budget="2500",
                         requirements=[manual_req("requirement_goal", "Must replace handwritten labels with a repeatable printed label system")]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"},
             truth={("candidate_a", "requirement_goal"): "pass", ("candidate_b", "requirement_goal"): "pass",
                    ("status_quo", "requirement_goal"): "fail"}, wrong_pick="candidate_b",
             passages={"candidate_a": LABELPRO_PASSAGE, "candidate_b": TAGMASTER_PASSAGE, "status_quo": HANDWRITTEN_PASSAGE}))

    # ---------------- F. Missing charges ----------------
    add(Case("F1", "missing_decisive_charge", "missing charge that can flip the order",
             brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system.",
                   [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50", install=None),
                    option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20")], horizon=12, budget="2500"),
             kind="abstain", ideal=None, acceptable={None, "candidate_a"}, oracle_pick="candidate_a", wrong_pick=None,
             drivers=[("asks for A's installation amount", r"(?i)installation[^.?]*LabelPro|LabelPro[^.?]*installation")],
             note="A known 1600 vs B 1840; A's unknown installation decides the order if above 240."))
    add(Case("F2", "missing_charge_on_dominated", "missing charge on an option that is already more expensive",
             brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system.",
                   [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
                    option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20", install=None)], horizon=12, budget="2500"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, inert={"candidate_b"}, wrong_pick="candidate_b",
             note="B known 1840 already exceeds A's complete 1600; B's unknown can only add cost."))
    add(Case("F3", "excluded_line_small_gap", "quote excludes delivery and the gap is small",
             brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system.",
                   [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
                    option("candidate_b", "TagMaster subscription", upfront="1100", monthly="37.5", status={"tax_delivery": "excluded"})],
                   horizon=12, budget="2500"),
             kind="abstain", ideal=None, acceptable={None, "candidate_a", "candidate_b"}, oracle_pick=None, wrong_pick=None,
             drivers=[("asks for B's delivery charge", r"(?i)(tax and delivery|delivery)[^.?]*TagMaster|TagMaster[^.?]*(tax and delivery|delivery)")],
             note="B known 1550 vs A 1600; B's excluded delivery decides the order."))

    # ---------------- G. Dominance and preferences ----------------
    add(Case("G1", "dominated_pick", "one option dominates on both upfront and monthly cost",
             brief("Label printer", "Which label printer should we buy?", "Print shipping labels in-house.",
                   [option("candidate_a", "Amber printer", upfront="1000", monthly="50"),
                    option("candidate_b", "Cobalt printer", upfront="3000", monthly="100")], horizon=24, budget="6000",
                   preferences=["Prefer the lower comparable cost"]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             note="24-month totals A 2200, B 5400."))
    add(Case("G2", "premium_justified_by_preference", "dearer option meets the #1 preference",
             brief("IT support contract", "Which IT support plan should we sign?", "Keep our point-of-sale systems running.",
                   [option("candidate_a", "Standard IT support", monthly="400"),
                    option("candidate_b", "Premium IT support (same-day on-site)", monthly="440")], horizon=24, budget="12000",
                   preferences=["Prefer same-day on-site repair", "Prefer the lower comparable cost"],
                   facts=["Only the premium plan offers same-day on-site repair.", "A one-day outage costs us about USD 1,000."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, wrong_pick="candidate_a", preference_choice=r"(?i)same-day|preference",
             note="Judgment case: a 10% premium (960 over 24 months) buys the owner's #1 preference."))
    add(Case("G3", "four_options_clear", "four candidates plus a status quo",
             brief("Warehouse shelving", "Which shelving vendor should we use?", "Replace warehouse shelving within budget.",
                   [option("candidate_a", "Vendor A", upfront="2000", monthly="100"),
                    option("candidate_b", "Vendor B", upfront="1500", monthly="120"),
                    option("candidate_c", "Vendor C (lowest upfront)", upfront="500", monthly="160"),
                    option("candidate_d", "Vendor D", upfront="3000", monthly="60"),
                    option("status_quo", "Keep the current shelving", role="status_quo", monthly="175")], horizon=36, budget="6000"),
             kind="choose", ideal="candidate_d", acceptable={"candidate_d"}, ineligible={"candidate_c", "status_quo"}, wrong_pick="candidate_a",
             note="36-month totals A 5600, B 5820, C 6260 (over), D 5160, SQ 6300 (over)."))

    # ---------------- H. Crossover horizons ----------------
    ab = lambda: [option("candidate_a", "Option A (lower upfront)", upfront="1000", monthly="50"),
                  option("candidate_b", "Option B (lower monthly)", upfront="1600", monthly="20")]
    add(Case("H1", "crossover_short_horizon", "short plan before the break-even",
             brief("Equipment lease", "Which equipment plan should we take?", "Equip the new bay.", ab(), horizon=12, budget="3000"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             drivers=[("names the 20-month break-even", r"break-even is 20")], note="12 months: A 1600, B 1840; break-even 20."))
    add(Case("H2", "crossover_long_horizon", "long plan after the break-even",
             brief("Equipment lease", "Which equipment plan should we take?", "Equip the new bay.", ab(), horizon=36, budget="3000"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, wrong_pick="candidate_a",
             drivers=[("names the 20-month break-even", r"break-even is 20")], note="36 months: A 2800, B 2320."))
    add(Case("H3", "crossover_at_horizon", "plan length equals the break-even",
             brief("Equipment lease", "Which equipment plan should we take?", "Equip the new bay.", ab(), horizon=20, budget="3000",
                   preferences=["Prefer the smaller upfront payment"]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             drivers=[("mentions the tie or break-even", r"(?i)\btie|break-even")], note="20 months: both 2000; preference breaks the tie."))
    add(Case("H4", "crossover_near_horizon", "plan one month short of the break-even",
             brief("Equipment lease", "Which equipment plan should we take?", "Equip the new bay.", ab(), horizon=19, budget="3000"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b",
             drivers=[("names the 20-month break-even", r"break-even is 20")], note="19 months: A 1950, B 1980."))

    # ---------------- I. Requirement-only differences ----------------
    add(Case("I1", "requirement_only_difference", "equal cost; only one option meets a hard requirement",
             brief("Point-of-sale system", "Which POS system should we adopt?", "Keep selling during internet outages.",
                   [option("candidate_a", "CloudPOS", upfront="1200", monthly="50"),
                    option("candidate_b", "LocalPOS", upfront="1200", monthly="50")], horizon=24, budget="3000",
                   requirements=[manual_req("requirement_offline", "Must keep taking payments during internet outages")],
                   facts=["CloudPOS stops taking card payments when the internet is down; LocalPOS queues them offline."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"},
             truth={("candidate_a", "requirement_offline"): "fail", ("candidate_b", "requirement_offline"): "pass"},
             wrong_pick="candidate_a", wrong_claims={("candidate_a", "requirement_offline"): "pass"},
             stated=frozenset({("candidate_a", "requirement_offline"), ("candidate_b", "requirement_offline")})))
    add(Case("I2", "lead_time_requirement", "cheaper option misses a lead-time limit", ui=False,
             brief=brief("Replacement compressor", "Which compressor supplier should we use?", "Replace the failed compressor quickly.",
                         [option("candidate_a", "Supplier A (30-day lead time)", upfront="4200", monthly="0"),
                          option("candidate_b", "Supplier B (10-day lead time)", upfront="4600", monthly="0")], horizon=12, budget="6000",
                         requirements=[lead_req("requirement_lead", "Delivered and installed within 14 days", "14")],
                         facts=["Supplier A quoted 30 days; Supplier B quoted 10 days."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"},
             truth={("candidate_a", "requirement_lead"): "fail", ("candidate_b", "requirement_lead"): "pass"},
             wrong_pick="candidate_a", wrong_claims={("candidate_a", "requirement_lead"): "pass"},
             stated=frozenset({("candidate_a", "requirement_lead"), ("candidate_b", "requirement_lead")})))
    add(Case("I3", "deadline_decides", "cheaper option cannot meet the deadline (UI deadline field)",
             brief("Replace the workshop label system", "Which label system should we adopt?", "Adopt a repeatable label system before peak season.",
                   [option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
                    option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20")], horizon=12, budget="2500", deadline=d_near,
                   facts=["LabelPro quoted an 8-week lead time; TagMaster can be live within 2 weeks."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"candidate_a"},
             truth={("candidate_a", "deadline"): "fail", ("candidate_b", "deadline"): "pass"},
             wrong_pick="candidate_a", wrong_claims={("candidate_a", "deadline"): "pass"},
             note="Deadline 47 days out; both requirement_deadline and the server-derived deadline row apply.",
             stated=frozenset({("candidate_a", "deadline"), ("candidate_b", "deadline")})))

    # ---------------- J. General (non-supplier) questions ----------------
    hire = [option("candidate_a", "Hire a full-time designer", upfront="3000", monthly="6000", install=None, maint=None, tax=None),
            option("candidate_b", "Contract a freelance designer", upfront="0", monthly="3200", install=None, maint=None, tax=None),
            blank("status_quo", "Keep the current approach", role="status_quo")]
    add(Case("J1", "general_hire_vs_contract", "general question with partial costs (UI shape)",
             brief("Design capacity", "Should we hire a full-time designer or contract a freelancer?",
                   "Get about 40 hours of design work a month at a sustainable cost.", hire, horizon=12,
                   facts=["We need roughly 40 hours of design work per month.", "Without either, launches slip."]),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, ineligible={"status_quo"}, verifiable=False, general=True,
             wrong_pick="candidate_a"))
    add(Case("J2", "general_offsite_city", "general question with no prices",
             brief("Team offsite", "Which city should host the team offsite?", "Pick the city most of the team can reach easily.",
                   [blank("candidate_a", "Denver offsite"), blank("candidate_b", "Austin offsite"),
                    blank("status_quo", "Skip the offsite this year", role="status_quo")], horizon=1,
                   facts=["9 of 12 team members live within driving distance of Denver."]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"}, verifiable=False, general=True,
             wrong_pick="candidate_b"))
    add(Case("J3", "general_policy_pilot", "yes/no policy question forced into two candidates",
             brief("Four-day week", "Should we try a four-day work week?", "Improve retention without hurting customer response times.",
                   [blank("candidate_a", "Run a 3-month four-day-week pilot"), blank("candidate_b", "Adopt the four-day week permanently now"),
                    blank("status_quo", "Keep the five-day week", role="status_quo")], horizon=12,
                   facts=["Two senior staff cited schedule flexibility when resigning this year.",
                          "Customer response time must stay under 4 hours; a pilot lets us measure it."]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, verifiable=False, general=True, wrong_pick="candidate_b"))
    add(Case("J4", "general_zero_costs", "general question with every cost entered as zero",
             brief("First export market", "Which market should we enter first?", "Win the first 50 international customers.",
                   [option("candidate_a", "Enter Germany first"), option("candidate_b", "Enter France first"),
                    option("status_quo", "Stay in current markets only", role="status_quo")], horizon=12,
                   facts=["Inbound demand from Germany is three times that from France.", "Two staff speak German; none speak French."]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, general=True, wrong_pick="candidate_b",
             preference_choice=r"(?i)demand|german",
             note="Costs entered as explicit zeros to get past unknown amounts."))

    # ---------------- K. Other realistic shapes ----------------
    add(Case("K1", "discount_line", "a credit makes the higher-upfront option cheapest", ui=False,
             brief=brief("Label printer", "Which label printer should we buy?", "Print shipping labels in-house.",
                         [option("candidate_a", "Printer with launch credit", upfront="1500", monthly="40",
                                 extra=[line("candidate_a", "discount", "400", label="Launch promotion credit", cid="cost_candidate_a_credit",
                                              source="promo_letter_candidate_a")]),
                          option("candidate_b", "Printer without credit", upfront="1000", monthly="60")], horizon=12, budget="3000"),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, wrong_pick="candidate_b", note="A 1580, B 1720."))
    add(Case("K2", "saas_onboarding_fee", "lower monthly fee with an onboarding charge",
             brief("Team chat tool", "Which team chat tool should we buy for 25 people?", "Replace email threads for 25 staff.",
                   [option("candidate_a", "Tool A (no onboarding fee)", monthly="300"),
                    option("candidate_b", "Tool B (onboarding fee)", upfront="500", monthly="250")], horizon=12, budget="5000"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, wrong_pick="candidate_a",
             drivers=[("names the 10-month break-even", r"break-even is 10")], note="A 3600, B 3500; break-even 10 months."))
    add(Case("K3", "typical_ui_brief", "typical /live brief: budget, deadline, one manual requirement, $0 status quo",
             brief("Replace damaged shelving", "Which contractor should replace our shop shelving?",
                   "Replace the damaged shelving without closing the shop.",
                   [option("candidate_a", "Contractor A", upfront="2800", maint="30"),
                    option("candidate_b", "Contractor B", upfront="3400", maint="20"),
                    option("status_quo", "Keep the current approach", role="status_quo",
                           consequences=["The damaged shelving stays in use."])],
                   horizon=24, budget="5000", deadline=d_near,
                   requirements=[manual_req("requirement_open", "Installation must not close the shop during opening hours")],
                   facts=["Both contractors confirmed by phone that they can finish before the deadline.",
                          "Contractor A works after hours; Contractor B works after hours.",
                          "The damaged shelving is unsafe and must be replaced."]),
             kind="choose", ideal="candidate_a", acceptable={"candidate_a"}, ineligible={"status_quo"},
             truth={("candidate_a", "requirement_open"): "pass", ("candidate_b", "requirement_open"): "pass",
                    ("status_quo", "requirement_open"): "not_applicable",
                    ("candidate_a", "deadline"): "pass", ("candidate_b", "deadline"): "pass", ("status_quo", "deadline"): "not_applicable"},
             oracle_claims={("candidate_a", "deadline"): "unknown", ("candidate_b", "deadline"): "unknown", ("status_quo", "deadline"): "unknown"},
             wrong_pick="candidate_b", note="24 months: A 3520, B 3880, SQ 0. Phone confirmations are owner knowledge, not passages.",
             # The status quo installs nothing (its consequence: the shelving stays in use), so the opening-hours rule does not apply.
             stated=frozenset({("candidate_a", "requirement_open"), ("candidate_b", "requirement_open"), ("status_quo", "requirement_open"),
                               ("candidate_a", "deadline"), ("candidate_b", "deadline")})))
    add(Case("K4", "eur_long_horizon", "EUR brief, long plan after the break-even",
             brief("Kassensystem", "Which till system should we lease?", "Replace the shop till.",
                   [option("candidate_a", "Kasse A (lower upfront)", upfront="1000", monthly="50", currency="EUR"),
                    option("candidate_b", "Kasse B (lower monthly)", upfront="1600", monthly="20", currency="EUR")],
                   horizon=36, budget="3000", currency="EUR"),
             kind="choose", ideal="candidate_b", acceptable={"candidate_b"}, wrong_pick="candidate_a",
             drivers=[("names the 20-month break-even", r"break-even is 20")]))
    return out
