# Round Robin improvement plan: from supplier comparator to AI meeting room

> **Note for readers of this repository.** This plan is part of the audit in `docs/audits/2026-11-29/` (see `REPORT.md`). Finding IDs such as `vision-gap-1`, paths beginning with `audit/` or `synth/`, and references to lens reports, probes, the four proposals (deliberation-engine, product-experience, real-model-readiness, simplify-rearchitect) and judges 1–3 all point into the audit's evidence bundle. That bundle holds the findings database, agent reports, proposals, judges' reports and analysis scripts, and is kept outside this repository.

**For:** the owner of Round Robin (`pkr26/round_robin`). **Date:** 2026-11-29.
**Basis:** the frozen snapshot (identical to commit `4e3416e` on `main`, when the repository had 2 commits) and the exhaustive audit: 329 de-duplicated findings in `audit/collected/verified.json` (274 confirmed, 55 unverified-low, **0 refuted, 0 disputed**; final severities 2 critical, 47 high, 170 medium, 110 low), the subsystem maps, 12 lens reports, the unit and test-suite reports, four competing improvement proposals and three independent judges.

**How this plan was made.** It starts from the strongest proposal, **deliberation-engine** (winner for judges 2 and 3, highest total score, 120). It grafts in the best ideas the judges named from the other three:
- **product-experience** (judge 1's winner): the product layer;
- **real-model-readiness**: the engineering underlay;
- **simplify-rearchitect**: process and code-health rules.

It applies every factual correction the judges found (Appendix A) and adds computed numbers: a cost and latency model, operating characteristics for the evaluation rules, and an exact power table (Appendix C).

**Conventions.**
- Finding ids such as `vision-gap-1` refer to `verified.json`. An asterisk (`*`) marks an unverified-low finding, which is reproduced before anyone works on it.
- `path:line` references are repo-relative to the snapshot; line numbers drift as later commits land. `backend/src/round_robin/` is shortened to its subpath where unambiguous, for example `orchestration/controller.py:264`.
- No claim in this plan rests on a refuted finding; none exists.

---

## 1. Executive summary

### Where Round Robin stands against the vision

The owner's vision is *"an office meeting room where we debate each and every thing, think from different perspectives, and finally get to the best answer — replicated using AI models."* Today Round Robin is a careful, safety-first comparator of 2–4 priced supplier offers. It has the hard, invisible half of a meeting room. It does not yet have the meeting.

- **The meeting is consultancy-shaped, not a debate.**
  - Three sealed memos are written from byte-identical prompts, and each adviser's "role" is its vendor name (`orchestration/controller.py:260`; deliberation-science-3).
  - A hard-wired OpenAI synthesizer picks the answer (`controller.py:264`, `orchestration/reporting.py:222`; deliberation-science-1, -4).
  - One auditor's unreferenced free-text "critical defect" can force a correction that overturns a unanimous panel (`orchestration/protocol.py:101`; deliberation-science-2).
  - Proposers never see each other's work, and none rebuts or revises; the only exchange is the synthesizer answering objections and the auditor challenging (**vision-gap-1, critical**).
  - In one fully exercised run, two of three advisers and the auditor preferred Option B. The report said "Choose Option A" and listed no dissent (vision-gap Probe 7).
- **One kind of question.** Only 2–4 priced options can be compared. "Should our bakery open a second location?" gets supplier-cost questions (docs-product-plans-3; `schemas/briefs.py:117-118`).
- **The meeting is invisible, and the owner is outside the room.**
  - The UI never shows what any adviser said (docs-product-plans-2), although an SSE stream exists unused (`api/events.py:152`).
  - An adviser's question to the owner is treated as a failure (real-llm-robustness-4).
- **Not yet real-model ready.** No real model has ever been called (audit-history-trajectory-1). In the audit's realistic fake-model harness:
  - natural-length outputs complete **0%** of meetings and produce a recommendation in **3%**, because of an 8,000-byte contribution footprint (`providers/base.py:18-30`; **real-llm-robustness-1, critical**);
  - output caps cannot hold hidden reasoning, and no effort control is sent (prompt-context-engineering-1);
  - the default $0.40 finishing reserve refuses the audit after four paid calls at flagship prices (cost-latency-economics-1).

  Three small changes take the harness from 3% to **94%** recommendations (`audit/lenses/real-llm-robustness.md` §3.2). The problem is calibration, not plumbing.
- **Effort is inverted.**
  - 23.6% of the 979 KB backend is a gated visual subsystem that can still take down text meetings (visual-core-4, budget-admission-2).
  - 69% of test files are audit-round pins (audit-history-trajectory-5).
  - About 14 audit/fix cycles ran in two weeks (audit-history-trajectory-1), and the audit evidence is about 10× the size of the source (complexity-metrics-12).
- **Real strengths to keep:**
  - durable steps, events and outbox, with at-most-once paid sends;
  - a ledger that cannot run away with money;
  - an exact Decimal calculator;
  - the owner-attestation readiness gate;
  - the independence barrier (`providers/base.py:87-88`);
  - "no self-certification" of objection resolutions (`research/discussion.py:263-270`);
  - owner scoping: 48 of 48 cross-owner probes returned 404 (`audit/lenses/security.md` §1).

### The plan in brief

1. **Build the Council, a meeting run by a deterministic chair.**
   - Three advisers with different *jobs* (functional lenses), rotated across vendors, answer independently with verbatim, server-verified quotes.
   - Code compiles a **Board** of positions, evidence, objections and cruxes.
   - Debate is spent only where the advisers disagree: one round-robin cross-examination, rebuttals by the challenged author, and an uninvolved vendor that checks contested decisive claims.
   - The answer is **computed** by a transparent, evidence-gated vote that always shows dissent. An LLM clerk writes the minutes but cannot change the outcome.
2. **The owner chairs.**
   - Ask any question: choose one, yes or no, or review a plan.
   - Confirm a one-screen Frame, watch the meeting live, and add facts, challenges, questions or options at round boundaries.
   - Leave with a one-page memo, the minutes and a decision record with a revisit date.
3. **Make real models work underneath.**
   - A model gateway sized for reasoning models;
   - a priced meeting plan, so money never runs out mid-meeting;
   - containment, so one bad event cannot stop the deployment.
4. **Prove it.** A preregistered benchmark (DecisionBench) tests the Council against the two baselines most likely to win:
   - the best single model with self-consistency at matched cost;
   - a three-vendor vote.

   If debate does not earn its cost, the product degrades gracefully to the vote.
5. **Change the process.**
   - Stop the audit spiral, with one register of findings.
   - Fix in place only what survives the redesign.
   - Delete what does not serve the meeting.

### The roadmap at a glance (sized for one owner working with AI agents)

| Phase | Weeks | What the owner has at the end |
|---|---|---|
| 0a Stop the spiral | ≈ 0.5 | One register with executable probes; a meeting-quality yardstick in CI; an audit moratorium |
| 0b Contain and meet real models | 2–3 | The current engine survives real models behind a flag; no single event can stop the deployment; 10 real transcripts read; the first real baseline numbers |
| 1 Council-Quick, any question, live room | 3–5 | Any choose-one or yes/no question; three lens advisers citing verified quotes; a computed answer with dissent; the meeting visible live |
| 2 Exchange, owner in the room, plan-and-price | 3–4 | Agreement-gated debate; owner verbs; priced plans; three-step onboarding; single-vendor mode; first data on whether debate pays |
| 3 Trust and polish | 2–3 | Memo-first exports; a Compare-offers template; injection defences; a recorded-meeting demo; weekly real-model quality checks |
| 4 Prove it and simplify | 3–5 | A preregistered study at matched cost; defaults chosen by data; the legacy pipeline deleted |
| 5 Grow | gated | Open ideation, research desk, templates, hosted pilot, calibration from outcomes |

**MVP:** end of Phase 2, about 9–12 weeks. The owner can ask anything, watch a real debate, steer it, and keep a memo and a decision record. **Proven default:** end of Phase 4, about 14–20 weeks.

### What happens to the findings

| Class | Critical | High | Medium | Meaning |
|---|---|---|---|---|
| **(a) Fix now** in the current code | 1 | 20 | 56 | The code survives any redesign, or a flagged interim patch is needed so real meetings can start. 3 of the 20 highs are process fixes |
| **(b) Superseded** by the redesign | 1 | 22 | 79 | Do not patch. Each closes when a named acceptance test passes on the new path |
| **(c) Disappears with a quarantine** (owner decision) | 0 | 5 | 35 | Visual, public web research, hosted mode |

§7 lists the first 25 fixes in order. Items 1–16 lead to the first ten real meetings; items 17–18 make it safe to change the protocol.

### The three decisions that matter most (§8)

1. **Who decides the answer.** Recommendation: a computed, evidence-gated vote, with the LLM chair kept only as an evaluation arm.
2. **The visual subsystem.** Recommendation: quarantine it now (mandatory either way), then delete it from main behind an archive tag.
3. **The evaluation budget.** Recommendation: about $85 in Phase 0, about $100–150 for economy screening, about $2–3.5k for the confirmatory study (only if screening promotes the exchange), and about $90–130 a month for continuous checks.

---

## 2. The target experience and the target deliberation design

### 2.1 Design principles and their research basis

The audit's deliberation-science lens derived these principles from verified research (`audit/lenses/deliberation-science.md` §6, §8). Each is enforced by code or by a test, not by a prompt alone.

| # | Principle | Basis | Consequence in Round Robin |
|---|---|---|---|
| P1 | Independent first, transparent aggregation second | Delphi (Dalkey & Helmer 1963); nominal group technique (Delbecq & Van de Ven 1971); Mediating Assessments Protocol (Kahneman, Lovallo & Sibony, *MIT Sloan Management Review* 60(3), 2019); voting carries most of debate's gain (Choi, Zhu, Li, arXiv:2508.17536) | Sealed openings; a computed vote over final positions; agreement shown, never treated as verification |
| P2 | Diversity by function, not costume | Identical roles degrade results (ChatEval, arXiv:2308.07201); persona prompts alone show a "persona tax" (Zheng et al., arXiv:2311.10054; Ferreira, Liu, Zheng, arXiv:2609.35875); dialectical inquiry (Mason 1969; Schweiger et al. 1986) | Seats are analytical *jobs* with checklists. Every seat still assesses every option on every criterion. Lenses must beat neutral sampling in an ablation (§5.3) |
| P3 | Surface unshared information | Hidden profiles (Stasser & Titus 1985) | Each lens must surface facts in its own domain. The Board flags findings that only one seat produced |
| P4 | Authentic dissent before assigned dissent | Nemeth, Brown & Rogers 2001 | Red-team duty goes to the seat least supporting the front-runner. No assigned advocate ever votes |
| P5 | Evidence is the currency of criticism | Verified-quote debate (Khan et al., arXiv:2402.06782; Michael et al., arXiv:2311.08702) | Claims, verdicts and challenges carry verbatim quotes checked by the server. Unsupported challenges are logged and never move the outcome |
| P6 | De-bias every judgment | Position bias (Wang et al., arXiv:2305.17926); self-preference (Panickssery et al., arXiv:2404.13076); identity bias and anonymization (Choi, Zhu, Li, arXiv:2510.07517) | Letters instead of vendors; seeded peer order; self-reference scrubbing; no LLM decides |
| P7 | Debate only where it carries information | The first exchange carries the benefit (Ferreira et al. 2026); more rounds before a vote hurt (Kaesberg et al., arXiv:2502.19130); agreement routing (Niu & Zhang, ARMOR-MAD, arXiv:2606.13197); refinement without new information does not help (Huang et al., arXiv:2310.01798) | An agreement gate; one exchange; an information-gain guard |
| P8 | Change your mind only for a reason | Models capitulate under challenge (Laban et al., arXiv:2311.08596; Wynn et al., arXiv:2509.05396) | Every position change must cite the handle of the evidence or argument that caused it; uncaused flips are flagged and counted |
| P9 | Lean, then calibrate | Verbalize confidence after considering alternatives (Tian et al., arXiv:2305.14975); verbal confidence is overconfident (Xiong et al., arXiv:2306.13063) | `p_best` is elicited last and shown as a "lean" range, never as a chance of being right; calibrated against outcomes later |
| P10 | The owner chairs; the code moderates | An LLM devil's advocate improves human group decisions (Chiang et al., IUI 2024, doi:10.1145/3640543.3645199); process outweighs analysis about 6:1 across 1,048 decisions (Lovallo & Sibony 2010) | The owner owns the agenda, pause points, interjections and overrides. Code enforces procedure |
| P11 | Beat the baselines most likely to win, at matched cost | Smit et al. (arXiv:2311.17371); Self-MoA (Li et al., arXiv:2502.00674), which aggregates repeated samples of the single top model; Q. Wang et al. (arXiv:2402.18272) | A matched-cost frontier against self-consistency and a vendor vote, with a computed kill rule (§5) |
| P12 | Explanations must improve reliance, not just acceptance | AI explanations raise acceptance whether the AI is right or wrong (Bansal et al., CHI 2021, arXiv:2006.14779); cognitive forcing reduces over-reliance (Buçinca, Malaya, Gajos, CSCW 2021, arXiv:2102.09692) | The memo shows the minority case and the crux before the "Going with" control. A reliance experiment tests whether the Board helps owners catch wrong answers (§5.6) |

### 2.2 What the owner sees and does

The full journey runs in about five minutes.

1. **Ask.**
   - `/` opens on one text box: "What do you need to decide?" It offers example chips and a status line ("Advisers: Claude ✓ GPT ✓ Gemini –", or "Demo advisers: connect a model in 2 minutes"), plus "Watch a recorded meeting".
   - The owner types the question and optionally attaches text, Markdown or CSV files (PDF text arrives in Phase 3).
   - A live hint quotes the meeting: "3 advisers · about 5 min · about $0.45 · at most $2.04".
2. **Frame.** The agenda builder classifies the question and proposes a **Frame**. It is deterministic, with one cheap intake call only when its completeness checks find gaps (cost-latency-economics-11*). The Frame holds:
   - **Kind:** `choose_one`, `yes_no` or `plan_review`.
   - **Options:** O1…O8, always including "Keep current / not now" as a *baseline*, plus the pseudo-option "Defer until we know X".
   - **What matters:** K1…K12, ranked by dragging, with must-haves flagged and optional typed limits such as budget ≤ X or deadline ≤ date.
   - **Facts:** each with its origin: owner, a document and its party, or a calculation.
   - **Unknowns:** each with a "decisive?" flag.
   - **Panel and depth.**

   The owner accepts each suggestion with one click or edits it. Unaccepted suggestions travel to the advisers labelled "unconfirmed", never as facts. This fixes whole-field laundering (security-1) and the one-suggestion limit (frontend-tests-6).
3. **Convene.** One click shows the price and time plan, who receives what (prior-audit-recheck-a-4) and the consent. If the worst-case plan does not fit the caps, Convene is blocked with $0 spent and a one-line fix.
4. **Watch.**
   - The room opens with a participant strip; statuses come only from committed events.
   - Opening cards arrive after about 60–75 s, each with a stance, a lean bar and the top reasons with source chips (verified ✓ or unverified ⚠).
   - Deterministic chair notes summarize each round, for example "2 lean O3, 1 leans O1. Crux X1: Elm St rent ≤ $4.2k/month."
   - The **Where they stand** grid shows option × seat, with flips and their causes. The **Cruxes** list says how each crux could be settled.
5. **Take part.** The five owner verbs are add a fact, challenge, ask, add an option, and pause/resume/stop (§2.10). Each is delivered at the next round boundary with a "heard at round N" receipt.
6. **Decide.**
   - The memo opens with the computed status: Agreed 3–0, Majority 2–1 with a minority report, Split ("it depends on X"), Needs evidence, or None of the options meets your must-haves.
   - It then shows the dissent in each dissenter's own words, what would change the answer (recomputed, not templated), next actions, a Decision Quality bar and the owner's decision record.
7. **After.** The owner can ask an adviser, add a fact and reconvene (blind openings plus a change summary), export, or record the outcome when the revisit falls due.

```
┌───────────────────────────────────────────────────────────────────────────────────────┐
│ Should Rosa's Bakery open a 2nd location or invest in online ordering first?        ✎ │
│ Round 2 of 3 · Cross-examination · 3:02 elapsed · $0.31 spent · at most $2.04 [Pause][Stop]│
├────────────────┬────────────────────────────────────────────────┬─────────────────────┤
│ FRAME          │ ◉ Evidence & numbers  ◉ Risk & execution  ◌ Fit  │ WHERE THEY STAND    │
│ O1 2nd site    │   Claude ✓            GPT · speaking     Gemini…  │        EN  RE  FA   │
│ O2 Online      │ ── Opening statements ─────────────────────────  │ O1     ·   ·   ●    │
│ O3 Both,staged │ ▸ EN leans O3 ▮▮▮▮▯ .50  1 margin ≈18% [D2✓][C1]  │ O2     ·   ●   ·    │
│ O4 Not now (SQ)│ ▸ RE leans O2 ▮▮▮▮▮▯ .60 "premortem: rent…" [D4✓]│ O3     ●   ◐   ·    │
│ DEFER          │ ▸ FA leans O1 ▮▮▮▮▯ .45  "good sites rare" (judgment)│ lean O3 .50–.60   │
│ What matters   │ ── Cross-examination (A→B→C→A) ────────────────  │ CRUXES · 2 open     │
│ 1 Cash ★ 2 Growth│ RE → FA: "'Good sites are rare' has no source."│ X1 Rent ≤ $4.2k?    │
│ Facts (5) ▸    │ YOU: "Our lease ends in March; +20% rent." ✓      │    FA yes · RE no   │
│ Unknowns (2) ▸ │   delivered to all advisers when this round ends  │ Asked of you (1) ▸  │
├────────────────┴────────────────────────────────────────────────┴─────────────────────┤
│ Say something to the panel…  [Add a fact ▾] to [Everyone ▾]   heard in ≈ 40 s   [Send] │
└───────────────────────────────────────────────────────────────────────────────────────┘
```

On mobile (≤ 640 px) the room becomes tabs (Transcript, Where they stand, Frame) with a sticky composer. Accessibility targets WCAG 2.2 AA: one polite live-region announcement per round, keyboard navigation, 4.5:1 contrast and 320 px reflow (prior-audit-recheck-a-11).

### 2.3 The panel: lenses, vendors and rotation

A **seat** is a (lens, vendor, model) triple. A **lens** is a procedure, not a persona. Every lens assesses every option on every criterion (the mediating-assessments idea) and gives an overall ranking.

| Lens (default three) | Job | Mandatory checks | Evidence focus |
|---|---|---|---|
| **Evidence & numbers** | Test what the facts and numbers actually say | Reconcile every total with the calculator; hunt for missing or hidden lines and unit traps; build an evidence × option consistency matrix (ACH, Heuer 1999); flag dominated options | Price tables, terms, calculations, data |
| **Risk & execution** | Test whether each option can be delivered and what breaks first | Each must-have and the deadline against the party's own written commitment, quoted verbatim; the top three failure modes per option; leads the premortem | Lead times, SLAs, contract terms, capacity |
| **Fit & alternatives** | Test whether each option serves the owner's ranked goals, and whether the right options are on the table | Goal fit per option; the honest case for the baseline and for deferring; at most two reframes (lease, phase, negotiate, hybrid) | Goals, ranked criteria, owner facts |
| *Customer & people* (Deep) | Day-to-day impact | Staff, training, customers, switching cost | Owner facts, documents |
| *Evidence analyst* (Deep) | Disconfirming evidence | Strongest evidence against the front-runner; instruction-like content in documents | All documents |

These lenses implement the plan the owner already wrote: "solution design, practical cost and delivery, and risks and missing evidence. All three still answer the central question" (`docs/PROJECT_PLAN.md:169`).

The seating rules:
- **Rotation.** For a per-run seed `s`, lens *i* goes to `vendors[(i + s) mod 3]`. The Latin square is recorded in the `seats` table, so evaluation can separate vendor effects from lens effects (deliberation-science-3).
- **Single-vendor mode** is first-class: one key, three lenses on one model. The memo discloses "Vendor diversity off; perspectives come from lenses". It is also an evaluation arm. The three-vendor validator goes (`schemas/provider_configuration.py:66-70`).
- **Failover keeps the lens.** If a seat's vendor fails permanently, the seat moves to the next healthy vendor, and the reduced diversity is recorded.
- **No chair seat.** The `moderators` setting disappears (`controller.py:264`; deliberation-science-4).
- **Owner view.** The owner always sees lens first and vendor second. Models never see vendors.

### 2.4 The rounds

```
R0 AGENDA → owner confirms Frame → R1 OPENINGS ×3 (sealed) → C1 BOARD
   C1 consensus     → R2a PREMORTEM ×1 (+ R4 sample verify, in parallel) → (verified decisive risk? → R2) else DECIDE
   C1 disagreement  → R2 CROSS-EXAM ×3 (ring A→B→C→A, anonymized) → C3 ROUTE → R3 REBUTTAL ×≤3
   contested decisive cells → R4 VERIFY ×≤2 (+1 sampled uncontested) → DECIDE → R5 MINUTES → PUBLISH
   Owner pause: at most once, after C1, only if a seat asked a blocking question that would change its position.
```

| Round | Who | Sees | Produces | Calls | Runs when |
|---|---|---|---|---|---|
| R0 Agenda | code, plus an optional cheap intake call | The question and attachments | The Frame draft; an evidence pack with short handles; an injection pre-scan; the price and time plan | 0–1 | always (intake only on gaps) |
| R1 Openings | every seat, sealed, in parallel | The confirmed Frame in neutral wording (no owner leaning), the evidence pack, its lens card. No peers and no parent conclusions (deliberation-science-11*) | Full option × criterion matrix (verdict, reason, verbatim quotes); lens findings; ≤ 2 alternatives; ≤ 2 owner questions (`blocking`, `would_change`); decisive unknown; ranking and `p_best` per option, written last | 3 | always |
| C1 Board | code | The openings | Quote verification; positions and matrix aggregation; cruxes by what-if recomputation; red-team assignment; owner-question triage | 0 | always |
| R2a Premortem | the red-team seat (least supportive of the front-runner) | Board summary and anonymized openings | "It is 12 months later and {front-runner} failed: why?" Risks with quotes; the strongest case for the runner-up, the baseline or defer; position after | 1 | consensus, except in Deep |
| R2 Cross-exam | every seat, in parallel | Its own opening ("yours"), peers as letters in seeded order, the crux list, its ring target | ≤ 5 challenges (target handle, defect type, argument, quotes or calculation, `decision_relevant`); concessions; provisional revisions, each with `change_cause` | 3 | disagreement, a verified decisive premortem risk, or Deep |
| C3 Route | code | The challenges | Unsupported challenges are logged and not routed. Verified, material and decision-relevant ones go to the *author* of the target | 0 | after R2 |
| R3 Rebuttal | only seats with routed objections | The challenges against their own claims | Concede, rebut with evidence, or mark a known-unknown; final cells and position with `change_cause` | 0–3 | ≥ 1 routed objection |
| R4 Verify | the vendor that neither wrote nor challenged the claim (single-vendor mode: a fresh-context call) | Only the claim, the counter-claim and the cited passages, in seeded order | `supports: yes / no / partially / cannot_tell`, with the quote used | 0–2, plus 1 sample | each contested decisive cell, plus one randomly sampled *uncontested* decisive cell |
| Decide | code | The final Board | The DecisionRecord (§2.8) | 0 | always |
| R5 Minutes | the clerk (rotated vendor) | The decision and Board, letters only | A headline naming the computed status and option; ≤ 3 reasons citing handles; the minority report; what would change; next steps. A template is used if the clerk fails | 1 | always |

**Call counts.**

| Depth | Calls |
|---|---|
| Quick (the vote profile) | 4 |
| Standard, consensus path | 6 |
| Standard, disagreement path | at most 13 |
| Deep (5 seats) | at most 20 |

Any depth may add one intake call. Today's protocol uses 6 calls, or 8 with a correction (`audit/lenses/cost-latency-economics.md` §1). The ring target makes the product's name literal and guarantees every opening a reader. A sparse topology matches fully connected debate at lower cost (Li et al., arXiv:2406.11776).

**Why the sampled verification matters.** A verified substring proves *provenance*, not *entailment*. Three seats can share one misreading (correlated errors: Kim et al., arXiv:2506.07962; the EVD-07 scenario). Checking one uncontested decisive cell per meeting with an uninvolved vendor catches this. In evaluation the sample rate is 100%, so the error rate is measured.

### 2.5 The chair is code; the clerk writes

The chair is a pure, versioned state machine (`deliberation/next_action.py`). It replaces `next_stage`/`correction_required` (`orchestration/protocol.py:44-102`). Its duties:
1. compile the agenda and handles;
2. seat the council and assign red-team duty;
3. police evidence (quotes, trust tiers, party-bound elimination, the injection pre-scan);
4. detect agreement and compute cruxes;
5. route turns (ring targets; objections go to authors, and nobody answers for an absent author, per `docs/FAILURE_HANDLING.md:141` and `docs/PROJECT_PLAN.md:202`);
6. gate and stop;
7. act as the owner's liaison, holding questions and applying interjections at round boundaries;
8. decide (§2.8);
9. commission and validate the minutes;
10. plan, price and reconcile spend.

```python
def next_action(s: MeetingState, spec: ProtocolSpec) -> Action:      # pure; property-tested
    if s.stage == "agenda":   return Pause("agenda") if s.agenda_unconfirmed else Spawn("opening", s.seats)
    if not s.barrier_closed:  return Wait()
    if s.stage == "opening":
        if s.valid_openings < 2:                                        return Decide("insufficient_openings")
        if s.blocking_owner_questions and not s.paused_once:            return Pause("owner_questions")
        if spec.depth == "quick":                                       return Decide()
        if s.consensus and spec.depth != "deep":                        return Spawn("premortem", [s.red_team]) + SampleVerify()
        return Spawn("cross_exam", s.live_seats)
    if s.stage == "premortem":  return Spawn("cross_exam", s.live_seats) if s.decisive_verified_risk else Decide()
    if s.stage == "cross_exam":
        routed = s.routed_objections()                                  # verified ∧ material ∧ decision-relevant
        if routed:                                                      return Spawn("rebuttal", sorted({o.author for o in routed}))
    if s.stage in {"cross_exam", "rebuttal"} and s.contested_decisive(): return Spawn("verify", s.uninvolved_verifiers(limit=2))
    if s.stage in {"cross_exam", "rebuttal", "verify"}:                 return Decide()
    if s.stage == "decided":  return Spawn("minutes", [s.clerk])
    if s.stage == "minutes":  return Publish()                          # template minutes if the clerk failed
```

**The clerk's contract, validated by code.**
- The headline must name the computed status and option.
- Every reason must cite resolvable handles.
- Every number must equal a calculator output.
- No claim may be called supported unless it is verified.
- The minority report and the positions are inserted by code, in each dissenter's own words; the clerk cannot remove them.

This keeps the useful half of product-experience's memo contract and drops its LLM chair. The LLM chair survives only as an evaluation arm (§5.3). If that arm ever wins, it can be swapped in behind the same `Decision` interface.

### 2.6 Disagreement tracking: the Board

The Board is an append-only projection, rebuilt from typed rows after every round and hashed (`board_sha256`). Minutes, memos and exports bind to an exact Board state. It contains:

- **Positions grid:** seat × option → rank and `p_best` per round (opening, then final), with a flip arrow and its cited cause. Uncaused flips are flagged.
- **Criteria matrix:** option × criterion → per-seat verdicts and an aggregate:
  - `pass` or `fail` only if the seats agree and the evidence is verified;
  - `contested` if verified evidence exists on both sides;
  - `unknown` otherwise.
- **Claim graph:** claims with `supports` and `refutes` edges and their quotes. Mutual refutation is recorded as a disagreement, not rejected as "circular support" (claims-discussion-7).
- **Objection ledger:** see §2.7.
- **Cruxes:** disputed cells and positions whose resolution would change the status or the recommended option, found by deterministic what-if recomputation, each with "how to settle".
- **Lens-unique findings and tabled alternatives:** findings only one seat produced (P3) and the alternatives seats put forward.
- **Owner inputs:** questions, answers, facts, challenges, added options and overrides.

### 2.7 Evidence rules and the objection lifecycle

**Verified evidence** is one of three things:
- a normalized verbatim substring of the cited passage (NFKC, collapsed whitespace and quote marks, at least 12 characters), where numbers in a numeric claim must appear in the quote or a cited calculation;
- a deterministic calculation output;
- an owner-attested fact.

This replaces ID-only support (`research/claims.py:30-31`; prompt-context-engineering-5).

**Trust tiers**, from high to low: the owner's brief and attestations; a party's own documents; retrieved pages; model assertions. Untrusted text is wrapped in labelled delimiters and the rule is restated after it, which is spotlighting (Hines et al., arXiv:2403.14720; prompt-context-engineering-6).

**Party-bound elimination.** A must-have `fail` can eliminate option *o* only on verified evidence from *o*'s own documents, an owner fact or a neutral source. A rival supplier's document can never eliminate a competitor (security-1).

| Status | Set when | Effect |
|---|---|---|
| `unsupported` | the challenge has no verified evidence | shown as "raised without evidence"; never routed; never eliminates or flips (deliberation-science-2) |
| `routed` | verified, material and decision-relevant | the target's author must answer in R3 |
| `conceded` / `rebutted` | the author accepts, or answers with stronger verified evidence | the cell or claim updates, or the challenge falls |
| `contested` | verified evidence on both sides | decisive → R4 verification; otherwise shown as open disagreement |
| `upheld` / `rejected` | the verifier's verdict | applied to the cell |
| `condition` | the author marks a known-unknown | becomes a readiness condition and a next-evidence item; **never** triggers a round (deliberation-science-5) |
| `unanswered` | the author's vendor failed | treated as contested; nobody answers for the absent author |
| `withdrawn` | only by the raiser, with a reason | logged |

**Version binding.** An event binds to the contribution version it answers (step id and `board_sha256`), not to the run-constant brief hash (claims-discussion-3). Free-text `critical_defects` and `dissent` stop being obligation sources. Every concern is a structured objection with an explicit severity (claims-discussion-5; `research/discussion.py:26-31`).

### 2.8 Aggregation with dissent: decision rule `board-decision-v2`

This is deliberation-engine's computed rule with judge 3's corrections applied:
- the status comes from **ranks**, not from pooled uncalibrated probabilities;
- "top" is defined unambiguously;
- assigned advocates never vote;
- an owner-weighted criteria cross-check is added.

```text
board-decision-v2   (pure, LLM-free, permutation-invariant; property-tested)
inputs: Frame (options incl. baseline, pseudo-option DEFER; criteria with owner ranks and must-haves),
        final Board (per seat: strict ranking over options ∪ {DEFER} and p_best; per cell: verdict + evidence status),
        calculator outputs, owner attestations.

1 eliminated(o) ⇐ (a) the calculator proves a must-have numeric limit fails, including the lower-bound case
                      "the known non-negative subtotal already exceeds the cap"                 [calculation-readiness-4]
                  (b) the owner attested "fail" on a must-have                                   [calculation-readiness-3]
                  (c) a final cell fail(o, must-have) whose verified quote comes from o's own documents, an owner
                      fact or a neutral source, and is not rebutted, rejected or contested       [security-1]
  A contested cell is "contested", never "fail".
2 quorum: at least 2 valid final positions, otherwise insufficient_openings (the single position is shown, labelled).
3 top(seat) = the seat's highest-ranked option among feasible ∪ {DEFER}. Assigned-advocate seats never vote.
4 status (first match):
    every option eliminated by rule 1                → no_feasible_option   (never on one unaudited model verdict) [calculation-readiness-2]
    DEFER has strictly the most first places         → needs_evidence       (lead with the decisive crux question)
    all tops equal                                   → consensus
    one option is top for a strict majority of seats → majority             (+ minority report: each dissenter quoted)
    otherwise                                        → split                (no single pick; the two strongest cases by
                                                                             Borda count, and the crux)
5 criteria cross-check (mediating assessments): S(o) = Σ_k w_k · v(o,k), where w are rank-order-centroid weights of the
  owner's ranked criteria (Barron & Barrett, Management Science 42(11), 1996: w_k = (1/m)·Σ_{i=k..m} 1/i) and
  v = 1 pass, 0.5 unknown or contested, 0 fail, taken from the aggregated matrix.
  If argmax S differs from the vote's top, add the decisive crux "your ranked criteria point to Oj; the advisers'
  overall judgment points to Oi". Readiness becomes conditional; the status is unchanged.
6 readiness (a separate axis): ready_to_choose ⇔ status ∈ {consensus, majority} ∧ no contested decisive crux ∧ no
  unconditioned known-unknown on the chosen option ∧ the existing owner-attestation gate passes (reports/readiness.py).
7 lean (display only): per option, the range of p_best across seats. A pooled probability is computed only after
  per-vendor calibration on the dev split (isotonic or Platt), and is never shown as a chance of being right.
8 what_would_change: for each crux, recompute steps 1–6 with the crux resolved the other way; list every resolution that
  changes the status or the recommended option.
```

**Why a computed rule.**
- Voting captures most of debate's gain (Choi et al.).
- An LLM judge reintroduces position, self-preference and identity bias (deliberation-science-4).
- A computed rule is permutation-invariant and testable.
- No single model can impose the answer without passing an evidence gate.

It also directly fixes the "two of three advisers preferred B, the report said A" failure (vision-gap Probe 7; deliberation-science-1). **Agreement and evidence stay on separate axes**, as the owner's own plan requires: "Display agreement and evidence separately … Do not invent a confidence percentage from a vote count" (`docs/PROJECT_PLAN.md:139`). An example status line: "Majority 2–1 for O3 · Conditional: Elm St rent not yet attested".

### 2.9 Stopping rules

1. **Plan and price at Start.** The worst-case path for the chosen depth is reserved, plus two repair attempts. If it does not fit the caps, Start is blocked with **zero spend** and a precise message. This supersedes the finishing reserve (cost-latency-economics-1) and the "denied mid-meeting after paying" class (worker-dispatch-3).
2. **Agreement gate.** On consensus, only a premortem and the sampled verification run.
3. **Information-gain guard.** R3 runs only for routed objections. No round runs if a seat's input packet hash equals its previous input.
4. **Exchange cap.** One cross-examination plus one rebuttal. There is no further back-and-forth (Kaesberg et al.; Ferreira et al.).
5. **Never skip a sent step.** Only *content* can be fenced, never a paid attempt (orchestration-control-2).
6. **Known-unknowns become conditions, not rounds** (deliberation-science-5).
7. **Time budgets per depth**, derived from calibrated p95 latency rather than the fixed 90 s / 600 s / 190 s constants (cost-latency-economics-7). Starting active-time ceilings: Quick 5 minutes, Standard 12, Deep 20.
8. **Owner Stop** is accepted from any non-terminal state and publishes a clearly labelled partial memo from what exists (api-meetings-events-8).

### 2.10 The owner in the room

| Verb or moment | What happens | Extra cost |
|---|---|---|
| **Confirm the Frame** (before any spend) | Item-by-item acceptance; the owner sees the price, time and recipients | 0 |
| **Answer an adviser's question** | At most one pause per meeting, after the openings, only for questions a seat marks `blocking` and `would_change`. A visible timer runs (default 3 minutes in the room, up to 24 h for a parked meeting). Answers become owner facts (`E-owner` handles). Non-blocking questions are shown and answered at leisure. This replaces the `unexpected_clarification` failure (real-llm-robustness-4) | 0 |
| **Add a fact** | It becomes an attested fact, delivered at the next round boundary. Each seat's next turn must **use it or dismiss it with a reason**. Changing position is not required (see the anti-sycophancy rule below) | 0 |
| **Challenge a claim** | Opens an owner-raised objection routed to the claim's author for the next round | 0, or 1 call after the last round |
| **Ask** | A question routed to one seat or to all, answered in the next round or as a standalone call | 1 call per seat asked |
| **Add an option** | Accepted before R2: every seat must assess it in R2. Later: it triggers Reconvene. Adviser-tabled alternatives (vision-gap-9) appear as chips the owner can accept the same way | ≈ 1 assessment per seat |
| **Pause / Resume / Stop** | Pause lets in-flight calls finish, starts no new round and freezes the active clock (reusing `orchestration/controller.py:527-535`). Stop is unconditional and publishes a labelled partial memo | 0 |
| **After the memo** | Accept; choose differently with a reason (recorded for calibration); ask an adviser (one bounded call with saved context); add a fact and reconvene (a linked child run with blind openings, where the previous memo is revealed only after openings, plus a change summary); attest facts; record the outcome at the revisit date | as stated |

**Timing contract.** Interjections apply only at round boundaries. No in-flight call is ever altered, so every round's inputs remain reproducible.

**The owner is the principal, not pressure (judge 3's correction).**
- The owner's leaning is never shown in openings: seats see the neutral agenda, not "I like Supplier A".
- Owner *values* become criterion ranks or weights, and owner *facts* become attested evidence.
- Evaluation tracks **owner-induced flips** and whether they are *correct*, using bench tasks with planted relevant and irrelevant owner facts (§5.6).

Owner attestation remains the only route to `ready_to_choose`, a strength the deliberation-science lens confirmed (`audit/lenses/deliberation-science.md` §3.10).

### 2.11 Uncertainty: agreement, evidence and lean, never "% chance"

The memo reports uncertainty on three separate axes:
- **Agreement:** 3/3, 2/3 or split, plus the number of contested decisive cruxes.
- **Evidence:** cells verified, contested and unknown, and open conditions.
- **Lean:** the per-option range of `p_best` across seats, for example "O3 0.50–0.60". Probabilities are elicited after the analysis and normalized server-side (±0.02 tolerance). They are never shown as a probability of being right (Xiong et al.).

**Calibration loop (Phase 5).** Decision records store the chosen option id, a success criterion and a revisit date. This fixes the outcome flow, where today the choice exists only in prose and the revisit date is always null (prior-audit-recheck-a-10). Once at least 30 outcomes exist:
- report a Brier score by lens, vendor and depth;
- show an isotonic map from lean to "satisfied with the choice", with its sample size.

Until then the UI says "lean", never "chance".

### 2.12 The deliverable: memo, minutes and decision record

```
DECISION MEMO · Rosa's Bakery expansion · Standard · 3 advisers · $0.58 · v1 · board 7f3c…
STATUS     Majority 2–1 for O3 "Online ordering now; decide the second site by 15 Feb"
           Conditional: Elm St rent not yet quoted (crux X1)
POSITIONS  Evidence & numbers ● O3 · Risk & execution ● O3 (changed from O2 because F5) · Fit & alternatives ● O1
LEAN       O3 0.50–0.60 · O1 0.30–0.45   (the advisers' lean, not a chance of being right)
MINORITY   Fit & alternatives: "A comparable site may be gone by spring; waiting costs the location."   [FA·r3]
WHY        1 Delivery margin ≈ 18% after platform fees                          [D2 ✓][C1]
           2 Savings cover a second site only with a loan                        [F2 owner][C2]
           3 Your lease ends in March, so relocating and expanding can be combined [F5 owner]
WHAT WOULD CHANGE THE ANSWER (recomputed)
           • X1 resolves "rent ≤ $4,200/month" → O1's cash must-have passes; the vote becomes 2–1 for O1
           • Delivery orders < 40/week in a 6-week trial → O2 fails "Growth"; status becomes split
NEXT       ☐ Two written rent quotes for Elm St (settles X1)   ☐ 6-week delivery trial   ☐ Ask for a lease extension
DECISION QUALITY  Frame ✓ · Alternatives ✓ · Information ◐ (weakest: rent unknown) · Values ✓ · Reasoning ✓ · Commitment ◐
YOUR DECISION     [Going with ▾]  [Revisit on ▾]  [Success looks like…]     Minutes ▸ Evidence ▸ Coverage & cost ▸ Export ▸
```

The bakery is fictional; the memo shows the intended shape.

- **Ordering.** The minority report and the crux appear *before* the decision control. This is a cognitive forcing function (Buçinca et al. 2021).
- **Decision Quality** scores six elements: Frame, Alternatives, Information, Values, Reasoning and Commitment (Spetzler, Winter & Meyer, *Decision Quality*, 2016). This generalizes the cost-only readiness reducer (`reports/readiness.py:6-34`) to any question.
- **Immutability.** Memos are immutable rendered snapshots and are never recomputed with today's code (exports-read-adapters-3).
- **Exports** are memo-first in Markdown, PDF and JSON. They always state the question, criteria, positions, minority view and cruxes (exports-read-adapters-2). They use wide-coverage fonts (exports-read-adapters-1) and labels instead of ids (prior-audit-recheck-a-6).
- **The demo** is a replay of a *recorded real meeting* through the same room components. Because recordings are committed to this public repository, the recorded meeting uses a non-confidential question and documents. It replaces the fictional sample world, which the engine cannot reproduce (`backend/src/round_robin/fixtures.py`, `frontend/app/workspace.tsx`; sample-fixtures-ui-3).

### 2.13 Worked example in brief

The owner asks: choose a label-printer supplier. O1 is Supplier A (cheaper), O2 is Supplier B and SQ is the status quo. The criteria are a 15 December deadline (must-have) and a total of at most $2,500 (must-have).

1. **Openings.**
   - Evidence & numbers (Anthropic this run) leans O1 and notes that A's support fee is monthly ("USD 19 per month" [E3 ✓]).
   - Risk & execution (Google) quotes A's terms, "dispatch within 6–8 weeks of order" [E5 ✓], marks O1:deadline `fail` and leans O2.
   - Fit & alternatives (OpenAI) leans O1 and tables "lease month-to-month".
2. **Board.** The openings disagree. The crux is cell O1:deadline. Red-team duty goes to Risk & execution.
3. **Cross-examination and rebuttal.**
   - Risk challenges O1:deadline with verified quote E5. Both others concede, citing E5.
   - Numbers challenges Risk's claim that B's installation is included. The quote says "installation quoted separately", so Risk concedes and marks the amount as a known-unknown, which becomes a condition.
4. **Decide.** "Consensus 3–0 for O2. Conditional: installation amount for O2 not yet quoted. If installation exceeds $640, O2 fails the budget must-have and the status becomes needs_evidence (recomputed)."
5. **Minutes.** The memo states the reason (A cannot meet the deadline, per A's own terms) and shows the leasing idea as a suggested option.

The owner sees *who* changed their mind and *why*.

---

## 3. Target architecture

### 3.1 Shape and layering

```
backend/src/round_robin/
  domain/        PURE  frame (question-first brief: kind, options, criteria, facts, unknowns), money,
                       calculator + currencies (harvested from research/), canonical_hash (one implementation)
  deliberation/  PURE  spec (ProtocolSpec registry), lenses (versioned cards), seating (Latin square), agenda, packets
                       (handles, anonymization, seeded order, trust tiers), schemas (per-stage contracts + salvage),
                       quotes (verifier), board (compiler), ledger (objection lifecycle), next_action, decide
                       (board-decision-v2), minutes (contract + template), simulator (scripted + adversarial personas)
  decision/      PURE  record (immutable DecisionRecord), build (small pure steps; a failing step degrades its section),
                       readiness (harvested), costs (harvested tradeoffs/questions/insights), quality, render/{md,pdf,json}
  gateway/       I/O   adapters/{openai,anthropic,gemini}, executor (exactly one send per invocation), recovery (pure),
                       health (provider_health), capacity (one CapacityModel per model), tariffs (dated catalog),
                       structured (per-provider keyword allowlist), transport (harvested), telemetry (model_calls)
  ledger/        I/O-light  planner (pure MeetingPlanner), holds, settlement, period attribution
  kept runtime:  worker/, dispatcher/, orchestration/{controller,admission,budget}.py fixed in place. The stage chain in
                 controller.py:516-568 is replaced by deliberation's executor; Celery/Redis stay (go/no-go after Phase 4)
  kept shell:    api/, database/, security/, operations/, reports/{exports,storage}.py
  frozen:        research/ (gate: the R bucket) · security/hosted.py + api/hosted.py (gate: the H bucket)
frontend/app/    / (composer) · room · memo · sample (replay) · settings   (query-param routes for the static export)
                 room/store.ts: one pure SSE reducer shared by live meetings, replays and tests
                 components/*: ≤ 300 lines and ≤ 12 state hooks each
evals/           DecisionBench cases, arms (= ProtocolSpecs), scorer, preregistered analysis, review.html
```

**Layering is enforced in CI with `import-linter`** (from simplify-rearchitect):
- `domain`, `deliberation` and `decision` import no `sqlalchemy`, `fastapi`, `httpx`, `celery` or `round_robin.database`;
- `deliberation` and `ledger` do not import each other;
- `gateway` does not import `deliberation.decide`.

This keeps the hard part (`next_action`, `decide`) pure and cheap to property-test.

### 3.2 Keep, simplify, rewrite, quarantine or delete

Sizes are bytes in the snapshot. The backend totals 979,240 B.

| Disposition | Paths (size) | What happens | Evidence |
|---|---|---|---|
| **Keep and fix in place** | Durable runtime: `database/models.py` (14 KB), `dispatcher/service.py` (16 KB), `worker/tasks.py` (32 KB), `worker/app.py`, outbox, fences, `api/commands.py` (6.6 KB), `frontend/app/api-client.ts` (24.6 KB) | Containment fixes (§7). `execute_step` (CC 152) is restructured into claim/authorize → send → receipt, with advance enqueued separately (§3.4). The logical-step key `(run_id, stage, round, stage_iteration, role_slot_id)` already carries `round` (`database/models.py:100,104`): seats become `role_slot_id` and rounds become `round` | complexity-metrics-1, concurrency-durability-1, worker-dispatch-1; concurrency lens: "each has a small, local fix" |
| **Keep and fix in place** | Ledger and admission: `orchestration/budget.py` (19 KB), `orchestration/admission.py` (10.9 KB) | A minimal ledger patch now. In Phase 2: a MeetingPlanner hold, per-run O(1) authorization and N concurrent meetings. Visual scans and `capacity_delay_seconds` heuristics are removed | budget-admission-1, -2, -5, -6; cost-latency-economics-1 |
| **Keep (harvest)** | Deterministic core: `research/calculator.py` (11.5 KB), `currencies.py`; `reports/readiness.py` (3 KB); `reports/tradeoffs.py` (34 KB), `questions.py` (31 KB), `insights.py` (5 KB) | Moves to `domain/` and `decision/`. The cost explainer runs only for options with cost lines, as evidence and candidate cruxes, never as the decision rule. Fix the unit and lower-bound bugs | calculation-readiness-4, -7, -8; the decision-report-builders map (0 false claims across thousands of statements) |
| **Keep** | Provider transport and payload parsing (`providers/transport.py`, 6.5 KB; the extraction logic in `http.py:234-262`), export escaping (`reports/exports.py` `markdown_literal`), `reports/storage.py`, the local security boundary (`app.py`), owner scoping, command receipts | Unchanged or extended | real-llm-robustness §3.4; security lens §1 |
| **Keep as rules** | Independence barrier (`providers/base.py:87-88`); no self-certification (`research/discussion.py:263-270`); cross-provider review (`worker/tasks.py:175-178`); claim-cycle detection (`research/claims.py:12-52`) | These become, in order: "openings are sealed"; "neither author nor raiser decides an objection"; "an uninvolved vendor verifies"; and the claim graph, now allowing mutual refutation | deliberation-science §3.10 |
| **Rewrite** | `orchestration/protocol.py` (5 KB, 8 of 12 policy keys unread), `policies.py` (6.7 KB), `circuits.py` (3 KB) | `deliberation/spec.py` + `next_action.py`; `gateway/recovery.py` + a `provider_health` table | complexity-metrics-6, orchestration-control-11, real-llm-robustness-5 |
| **Rewrite** | Controller stage chain (`controller.py:516-568`), `_ensure_steps` (`:259-279`), `_reserve_correction` (`:285-325`) | The deliberation executor. Admission, eligibility, cancel, fences and `finalize_run` are kept (`:329-497`) | vision-gap-1, deliberation-science-3, -4 |
| **Rewrite** | `orchestration/reporting.py` (28 KB; `build_report` CC 178), `schemas/runtime.py` (19.5 KB; publication gate CC 142), `reports/read_adapters.py` (14.7 KB) | `decision/build.py`: a pipeline of small pure functions producing an immutable, hashed DecisionRecord. A thin frozen legacy reader serves pre-Council reports until they are exported | complexity-metrics-1, -3; exports-read-adapters-3 |
| **Rewrite** | `research/discussion.py` (22.6 KB) | `deliberation/ledger.py` (§2.7). Keep the attestation machinery (`:291-370`) | claims-discussion-1, -3, -5, -9; tests-slice-2-4 |
| **Rewrite** | `providers/base.py` (12.9 KB: footprint, 13-field `ProviderOutput`), `providers/http.py` (21.9 KB), `providers/structured.py` (1.3 KB), `providers/simulated.py` (3.7 KB: byte-identical, always-pass) | `gateway/adapters/*`, `deliberation/schemas.py` and `packets.py`, and a scripted, disagreeing simulator with adversarial personas (sycophant, hallucinating critic, shared false evidence, supplier injection) | real-llm-robustness-1, -2, -4, -9; prompt-context-engineering-1, -7; tests-slice-1-1 |
| **Rewrite** | `api/events.py` (23 KB), `api/preflight.py` (18 KB), `schemas/provider_configuration.py` (3.6 KB), `schemas/briefs.py` | SSE as the room's only live channel, plus `/board` and an ordered `/transcript`; a MeetingPlanner quote; configuration v2 written by Settings; the Frame | api-meetings-events-8, -9; docs-product-plans-2, -3; vision-gap-11 |
| **Rewrite** | `frontend/app/live-workspace.tsx` (87 KB, 45 state hooks) and `live.css` | Room components plus `room/store.ts`. Extract the exact money formatting into `lib/money.ts` | complexity-metrics-4; docs-product-plans-2 |
| **Rewrite** | `experiments/evaluation.py` (25 KB), `paired.py` (10.4 KB) | `evals/`, at most 40 KB: the DecisionBench scorer and the preregistered analysis | experiments-evaluation-stats-1..-9 |
| **Quarantine** (off; gate to re-enable) | Public web research: `research/fetcher.py` (19 KB), `service.py` (22 KB), `search.py`, `queries.py` | Gate: the R bucket (research-retrieval-1, tests-slice-5-3, …). Returns as a "research desk" seat whose quotes are verified | §7 class (c) |
| **Quarantine** | Hosted identity: `security/hosted.py` (10.8 KB), `api/hosted.py` (3.3 KB) | Gate: the H bucket (app-config-security-1, -3, -4, -6) plus per-owner throughput | §7 class (c) |
| **Delete** (archive tag first; owner decision D2) | The visual, image and native subsystem: `visual/` (117 KB), `api/visual.py` (43 KB), `worker/image_tasks.py` (44 KB), `providers/images.py` (24 KB), `database/visual_models.py` (3.7 KB) = **231 KB (23.6%)**; `frontend/app/design/` (33.5 KB); `scripts/native-renderer.mjs` and its Dockerfiles; `experiments/visual_evaluation.py` (17.6 KB); 71 visual-named test files (≈ 550 KB) | Cut the core couplings first. simplify-rearchitect's list matched a full grep exactly (judge 2): `app.py:87`; `ops.py:29`; `dispatcher/service.py:260`; `operations/recovery.py:21,139,254,347,382`; `operations/deletion_scope.py:30-54`; `operations/durability.py:172-178`; `orchestration/configuration.py:37`; `orchestration/admission.py:6,103,203`; `api/commands.py:56`; `api/drafts.py:208`. Leave its tables in place and drop them in a later migration | visual-core-4, budget-admission-2, visual-image-worker-9 |
| **Delete** | The fictional sample world: `fixtures.py` (24.8 KB), `fixture_api.py` (2.4 KB), `frontend/app/workspace.tsx` (72.8 KB), `contracts/sample.json` (194 KB), `sample.schema.json` (60.5 KB) | Replaced by recorded real meetings (Phase 3) | sample-fixtures-ui-3, -8; complexity-metrics-11 |
| **Delete** | Study machinery: `experiments/study_runner.py` (57 KB, after porting its debate-sequencing ideas), `runner.py` (22.4 KB), `journal.py` (9.6 KB), `adapters.py` (5.9 KB), `release.py` (8.5 KB) | A second orchestrator and ledger. Every arm runs on the product engine | prior-audit-recheck-b-4; experiments-debate-runner-1, -4 |
| **Delete** | The footprint and finishing-reserve machinery: `providers/base.py:14-30`; `budget.py` finish hold (`:195-315`) once the planner ships | Replaced by token budgets and the meeting hold | real-llm-robustness-1; cost-latency-economics-1 |
| **Archive** | `docs/evidence/` (15.5 MB) as a release asset; 439 KB of plan prose (`PROJECT_PLAN.md`, `IMPLEMENTATION_BLUEPRINT.md`, `FAILURE_HANDLING.md`, …) | Becomes `docs/PRODUCT.md`, `docs/ARCHITECTURE.md`, a generated `STATUS.md` and the register | complexity-metrics-12; docs-product-plans-6, -7; docs-eng-failure-ops-10 |

### 3.3 Data model additions

These are typed tables with an Alembic migration. They replace state in the untyped `run.configuration` JSON, which today holds 63 keys written from 25 files (complexity-metrics-7).

```text
frames(meeting_id, version, kind, question, options[], criteria[], facts[], unknowns[], accepted_items[], timezone)
seats(run_id, seat_id, letter, lens_id, lens_version, vendor, model, assignment_seed, duties[])
steps (existing) + seat_id (= role_slot_id), round, contract_version, packet_sha256, peer_order_seed
quotes(id, run_id, step_id, evidence_id, text, start, end, verified, method)
cells(run_id, seat_id, round, option_id, criterion_id, verdict, reason, quote_ids[], change_cause_kind, change_cause_ref)
positions(run_id, seat_id, round, option_id, rank, p NUMERIC(5,4), change_cause_kind, change_cause_ref)
objections(id, run_id, raised_by, raised_in_step, target_kind, target_id, target_author, defect_type, severity,
           decision_relevant, argument, quote_ids[], calc_ids[], evidence_verified, status, resolution_step_id)
objection_events(id, objection_id, step_id, actor, action, quote_ids[], board_sha256, at)
cruxes(id, run_id, kind, option_id, criterion_id, seats_for[], seats_against[], decision_impact, status, would_settle)
owner_inputs(id, run_id, kind ∈ {answer, fact, challenge, question, option, override, accept, outcome}, seat_id, text, at)
decisions(run_id, rule_version, status, recommended_option_id, agreement, lean_ranges, eliminated, minority,
          conditions, crux_ids, what_would_change, board_sha256, computed_from_step_ids, record_sha256)
decision_records(meeting_id, chosen_option_id, owner_confidence, success_criterion, revisit_on, outcome)
protocol_specs(spec_id, spec_hash, body)       # every run pins spec_id + spec_hash (orchestration-control-8)
model_calls(...)                               # one row per attempt (§4.9)
provider_health(provider, model, state, opened_at, backoff, probe_attempt_id)
```

Database constraints enforce these invariants for the new state (persistence-schema-6):
- `p` lies in [0, 1];
- every assessed option belongs to the Frame;
- `target_author` equals the author of the target;
- an objection's status follows the transition table.

### 3.4 Transactions and isolation

This corrects judge 2's finding against deliberation-engine §2.14, which ran Board compilation and `decide()` inside the barrier-close transaction:

```
T1 claim + authorize  (run row, hold row, provider slot)  → COMMIT
   send               (no database lock held; absolute deadline; streaming)
T2 receipt            (usage → price → settle; raw output blob; model_calls row; step settled in EVERY branch) → COMMIT
   enqueue "advance" through the outbox                   (never call advance inside the receipt; worker/tasks.py:370)
T3 advance            (load MeetingState → Board compile → next_action/decide → spawn steps idempotently through
                       uq_logical_step) → COMMIT
   any exception in T3 quarantines only that run: status failed, stop reason report_publication_blocked,
   contributions kept, diagnostic event emitted. The dispatcher and other runs continue.
```

This is the containment rule from real-model-readiness §2.8. Domain errors get a `RoundRobinError` base class, so `invalid_frozen_inputs` means only what it says (`controller.py:571-578`; complexity-metrics-1, claims-discussion-6).

### 3.5 Protocols as data

Every preset and every evaluation arm is an immutable, hashed `ProtocolSpec` (from simplify-rearchitect): seats, lenses, depth, gates, caps, effort table and decision rule version. A run pins `spec_id` and `spec_hash`. Editing a spec creates a new version, so in-flight and awaiting-input meetings finish under their own version (orchestration-control-8). Quick, Standard and Deep, the baselines S1–S5 and the ablations all run on the **same engine**, which makes it impossible for the study to diverge from the product (prior-audit-recheck-b-4).

### 3.6 Size and complexity budget

| Metric | Today (measured) | Target, end of Phase 4 |
|---|---|---|
| `backend/src` | 979 KB, 104 files | ≤ 650 KB with visual deleted. A CI ratchet means it never grows |
| Visual subsystem | 231 KB of source, ≈ 550 KB of tests (71 files), 33.5 KB of UI | 0 in main (archive tag) |
| `experiments/` | 160 KB: a second orchestrator and ledger | `evals/` ≤ 40 KB |
| `frontend/app` | 255 KB: one 87 KB component with 45 hooks, and a 73 KB fixture app | ≤ 160 KB; no file over 400 lines; ≤ 12 hooks per component |
| Functions over CC 20 | 103 of 781 (complexity-metrics-3) | 0 in new packages (C901 ≤ 15 enforced) |
| Model-facing prompt text | ≈ 2.3–2.7 KB, about 0.3% of the backend (visual-core-4) | ≈ 15 KB of versioned lens and stage cards |
| Literal failure codes | 352, including 58 `BudgetDenied` | A typed taxonomy of ≤ 40 reasons and ≤ 8 spend refusals |
| Backend tests | 4,787 cases, ≈ 2.7 MB; 69% audit-round pins | ≤ 1.5× source bytes; no audit-named files; every journey asserts a decision |
| Docs | 15.5 MB of evidence, 439 KB of prose | Evidence archived; ≤ 100 KB of prose; generated `STATUS.md` |

**CI budgets that fail the build** (from simplify-rearchitect):
- ruff with C901 ≤ 15 on new packages;
- pyright on new packages;
- files ≤ 600 lines and functions ≤ 60 lines;
- test bytes ≤ 1.5× source bytes;
- no committed file over 1 MB and no `docs/evidence/`.

### 3.7 Test reset

1. **Port the invariants first.** Port the tests that guard money and ledger invariants, fences and idempotency, owner scoping, SSRF, export escaping, the calculator and the readiness truth table. The port list is simplify-rearchitect §2.11.
2. **Quarantine the pins.** Move the 383 mutation- and regression-named files (audit-history-trajectory-5) to a non-blocking nightly `legacy_tests/`. Delete each with the module it pins.
3. **Add tests by behaviour**, in tiers:
   - Tier 0: static checks;
   - Tier 1: pure scenario tables and Hypothesis properties on `decide()`, the ledger and the planner;
   - Tier 2: crash boundaries and the spend state machine, Schemathesis, the owner-scoping matrix, cassette conformance;
   - Tier 3: journeys that **assert decisions** and generate the frontend fixtures (frontend-tests-7);
   - Tier 4: the realistic-fake meeting SLO harness;
   - Tier 5: real models.
4. **Rules.**
   - No test imports another test module (tests-slice-6-9).
   - No audit-round names.
   - Every new defect lands first as an `xfail(strict=True)` test.

---

## 4. Real-model readiness

### 4.1 What breaks today, and the Phase-0 survival flag

Today's envelope is sized for a model that does not exist: small, terse, non-reasoning and perfectly obedient. Real-model variance is treated as fatal (real-model-readiness §1).

The Phase-0 flag `ROUND_ROBIN_REAL_MODEL_V0` reproduces the lens counterfactual on the *current* engine, so real transcripts exist in week 2–3 while the Council is built. It covers:
- footprint off;
- packet ceilings 400 KB, with an initial packet of 200 KB;
- per-stage effort;
- caps sized for reasoning;
- stray fields stripped;
- final-role failover to another vendor;
- a finish reserve sized from worst-case bounds, or refusal at Start;
- the stop-reason map;
- cached tokens priced at the input rate;
- the reported model recorded.

These patches, together with the durable adapter, ledger and paid-work fixes they depend on, are fix-cycle items 7–16 (§7.4). Only the four flagged items (9–12) are temporary: each is deleted when its Council replacement lands.

### 4.2 Limits: tokens, not bytes

- **Delete** `MAX_CONTRIBUTION_FOOTPRINT`, `contribution_footprint()`, `MAX_INITIAL_PACKET_BYTES`, the 2,000-character passage limit and the "keep the response concise" instruction (`providers/base.py:16-30,122-127`; `providers/http.py:125`).
- **Visible budgets scale with the brief.** An opening gets 600 + 90 × (options × criteria) + 150 × findings tokens; a 4 × 6 matrix needs about 3.7K. They are stated to the model as targets and never enforced by rejection. Over-long prose is trimmed server-side with a marker.
- **One `CapacityModel` per configured model** holds the context window, maximum output, accepted efforts, bytes per token (measured in Phase 0) and tariffs. It is used by preflight, the adapters, spend and the contracts. Property test: *preflight admits a packet ⇔ the adapter admits it* (prior-audit-recheck-a-2; audit-history-trajectory F8).
- **Feasibility:** `ceil(1.25 × est_input) + max_output_tokens ≤ 0.9 × context_window`. Evidence limits per meeting are ≤ 200,000 characters and ≤ 150 passages chunked on paragraph boundaries; uploads count toward the quote.
- **Deterministic compaction**, never self-truncation. Peers appear as compact tables (stance, cells with ≤ 200-character reasons plus handles, objections). The full JSON stays stored. Owner and run ids and hashes are removed from packets (providers-text-10*).

### 4.3 Reasoning controls and request shapes per vendor

These were verified on 2026-11-29 in real-model-readiness §2.3.2 and Appendix A; judge 2 re-checked the Anthropic facts against Anthropic's published API reference.

| | OpenAI Responses `POST /v1/responses` | Anthropic Messages `POST /v1/messages` | Gemini `models/{m}:streamGenerateContent?alt=sse` |
|---|---|---|---|
| Layout | `instructions` = system text; `input` = meeting context (shared prefix), then the stage block | `system`; content block 1 = meeting context with `cache_control: {type: "ephemeral"}`, block 2 = stage block | `systemInstruction.parts`; `contents[0].parts` = [context, stage] |
| Structured output | `text.format = {type: "json_schema", name, strict: true, schema}` | `output_config.format = {type: "json_schema", schema}` | `responseMimeType: "application/json"` + `responseJsonSchema` |
| Reasoning control | `reasoning.effort`; GPT-6.2 Sol and Astra reject `none`; the default is `medium` | `output_config.effort` (`low` … `max`). On Opus 5.5 thinking is always on: **omit `thinking`**, because `disabled` and `budget_tokens` return 400. The default effort is `medium` | `thinkingConfig.thinkingLevel` (required for Gemini 4; Carbon accepts low, medium and high); thinking cannot be disabled; never send `thinkingBudget` with `thinkingLevel` (400) |
| Cap semantics | `max_output_tokens` includes reasoning | `max_tokens` includes thinking | `maxOutputTokens` includes thoughts; `MAX_TOKENS` can return empty output that is still billed |
| Never send | sampling parameters with reasoning models; background mode (stores data); keep `store: false` | `temperature`, `top_p`, `top_k` (400 on API version `2026-10-21`); assistant prefill; any field named or framed as "reasoning" (classifier `reasoning_extraction` refusals) | — |
| Truncation signal | `status: "incomplete"`, `incomplete_details.reason: "max_output_tokens"` | `stop_reason: "max_tokens"` | `finishReason: "MAX_TOKENS"`; also `CONTINUATION` on Gemini 4 |
| Usage to settle | `input_tokens` (includes cached and written), `cached_tokens`, `cache_write_tokens`, `output_tokens` (includes `reasoning_tokens`) | `input_tokens`, `cache_read_input_tokens`, `cache_creation.ephemeral_5m/1h_input_tokens`, `output_tokens` | `promptTokenCount` (includes `cachedContentTokenCount`), output = `candidatesTokenCount + thoughtsTokenCount`, *not* total − prompt (`http.py:281-282`) |
| Reported model, request id | `model`, `x-request-id` | `model`, `request-id` | `modelVersion`, `responseId` |

**Per-stage effort and caps.** These are initial priors. In Phase 4 they are recalibrated as `cap = roundup(1.3 × p99.5(output incl. reasoning))` per (stage, model, effort), from telemetry.

| Stage | Effort, Standard | Quick / Deep | `max_output_tokens` | Visible target |
|---|---|---|---|---|
| intake (only on gaps) | low | low / low | 4,000 | ≤ 600 |
| opening | medium | low / high | 16,000 | 600 + 90 × cells + 150 × findings |
| premortem, cross-exam, rebuttal | medium | — / high | 12,000 | ≤ 1,500–2,000 |
| verify | low | — / medium | 6,000 | ≤ 600 |
| minutes | low | low / medium | 8,000 | ≤ 900 |
| repair turn | low | low | 6,000 | — |

**The truncation ladder** never resends an identical body; request-body hashes assert this:
1. If reasoning is ≥ 60% of the output, retry with effort one level lower.
2. Otherwise raise the cap × 1.5 from the plan's contingency.
3. Then fail over to the next healthy vendor.

The configuration stores each model's accepted effort values. Validation fails if a stage's effort cannot be mapped; Carbon has no `xhigh`, for example.

### 4.4 Structured outputs: per-stage schemas, static handles, salvage, conversational repair

- **One immutable schema per stage**, for example `rr_opening_v1`, `rr_crossexam_v1`, `rr_rebuttal_v1`, `rr_premortem_v1`, `rr_verify_v1`, `rr_minutes_v1` and `rr_intake_v1`.
  - A field a stage must not emit does not exist in its schema, so stray `questions` become impossible outside intake (real-llm-robustness-4).
  - Analysis fields come first and the verdict last. Every field has a one-line description of its downstream effect (prompt-context-engineering-7).
  - `questions_for_owner` is legal in every stage, at most 2 items.
- **Static short handles** replace 37–69-character hex ids, which today sit among ID-shaped decoys (real-llm-robustness-9, claims-discussion-8). The handle families are:
  - options O1–O8 plus DEFER;
  - criteria K1–K12;
  - evidence E1–E150;
  - calculations C1–C40;
  - claims A1–E30;
  - objections X1–X60;
  - seats A–E.

  That is about 430 enum values, under OpenAI's 1,000 limit. Each family is one `enum` under `$defs`, **static per schema version** rather than per request. Schemas then stay byte-stable, which keeps provider-side prefix and compiled-grammar caches and the contract hash stable (judges 1–3). A well-formed handle that is absent from the packet is dropped server-side and its basis downgraded to `unsupported`. It never rejects the contribution. A CI schema-budget test checks the enum totals, depth and property counts per vendor.
- **Per-provider keyword allowlist**, replacing the Anthropic-only blocklist (`providers/structured.py:7`). Strip `minLength`/`maxLength` for Anthropic and Gemini. For OpenAI strict mode their status is **unverified**: the conformance matrix marks them supported except for fine-tuned models (`audit/lenses/prompt-context-engineering.md` §6), while `audit/lenses/real-llm-robustness.md` §6 cites a December 2025 rejection report. Settle it with a Phase-0 probe (§4.10). If OpenAI counts a `$defs` enum more than once, fall back to `pattern: "^E[0-9]{1,3}$"` for OpenAI only.
- **Salvage first, deterministically and recorded.** No paid call is made to drop unknown handles, keep the first of duplicate cells, trim over-length strings, turn an out-of-set recommendation into an `alternatives` entry, or record uncovered cells as `not_assessed`.
- **Conversational repair** happens only when nothing usable remains. It resends the same packet, adds the rejected output as an assistant or `model` turn, and adds a user turn with exact diagnostics: JSON path, offending value (≤ 200 characters), allowed handles, size against target. A diagnostic is never just `path: "$"` (providers-text-8).
- **Validation moves into the worker**, after the adapter returns. Simulated, scripted and real outputs then all meet one contract (tests-slice-2-3).

### 4.5 Streaming, deadlines and task limits

All three adapters stream. Streaming gives liveness, time to first token and the partial usage that live cards need.

| Stage | Connect | First content (after headers) | Inactivity *after* first content | Hard ceiling |
|---|---|---|---|---|
| intake, verify | 10 s | 60 s | 30 s | 120 s |
| opening, premortem, cross-exam, rebuttal | 10 s | 150 s | 30 s | `min(240 s, 20 + cap/50)` |
| minutes | 10 s | 90 s | 30 s | 180 s |

- **The inactivity timer starts only at the first content delta**, because reasoning models can be silent for minutes.
- **Celery and Redis limits must move together** with any cap increase. Today they are `task_soft_time_limit=115`, `task_time_limit=120` and `visibility_timeout=180` (`worker/app.py:10-12`). The Phase-0 patch sets 420 s, 450 s and 1,800 s.
- **Minimum viable deadline** (worker-dispatch-5). A call is authorized only if `min(hard_ceiling, remaining_active − p95(remaining mandatory))` is at least the stage p50 × 1.2. Otherwise it is skipped *without sending*.

### 4.6 Failure taxonomy and failover

One taxonomy replaces the codes scattered across `http.py:216-262` and `policies.py:11` (real-model-readiness §2.4).

| Raw signal | Kind | Billing | Seat stages | Single-seat roles (verifier, clerk, intake) |
|---|---|---|---|---|
| DNS, connect or TLS failure before the body is sent; local pre-send refusal | `not_sent` | not billed | retry once after 1–2 s | same |
| 400 invalid request | `request_invalid` | not billed (verified in Phase 0); alert | abstain | fail over once; alert |
| context overflow (`model_context_window_exceeded`) | `context_overflow` | exact | re-render at the next compaction level | same, then a larger window |
| 401 / 403 / model 404 / quota exhausted (`insufficient_quota`, `enforced_spend_limit_reached`, Gemini daily `QuotaFailure`) | `auth` / `model_unavailable` / `quota_exhausted` | not billed | disable the provider until a free models-API recheck passes; the seat keeps its lens on the next vendor | fail over; alert |
| 408, 409 | `transient` | not billed | retry once with backoff | retry once, else fail over |
| 429 (`retry-after`, Gemini `RetryInfo`) | `rate_limited(hint)` | not billed | wait for the hint if it fits the slack, else move | fail over unless the hint is ≤ 20 s |
| 500/502/503/504, Anthropic 529, OpenAI `server_is_overloaded` | `overloaded` | not billed | retry once (honouring `retry-after`) | **fail over immediately** |
| timeout or dropped stream after send; lost worker | `ambiguous` | provisional at the bound | new attempt with its own reservation if the plan allows | fail over |
| truncation | `truncated(reasoning share)` | exact | truncation ladder | same, then fail over |
| refusal (OpenAI refusal or `content_filter`; Anthropic `refusal` + `stop_details`; Gemini `SAFETY`, `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII`, `RECITATION`) | `safety_stop(category)` | exact | abstain, recorded and shown | **one** labelled cross-vendor failover ("Anthropic declined to verify this; Google verified instead") |
| unparseable or schema-invalid despite strict mode | `malformed` | exact | one conversational repair | one repair, else fail over |
| unknown handle, coverage gap, duplicate | `content_gap` | exact | salvage, no call | salvage |
| any unmapped stop | `unmapped_stop` | exact | one repair with diagnostics; alert | fail over; alert |

**Role recovery in the Council is simpler than today's:**
- A seat that is still missing is excluded and recorded; the quorum is 2.
- A verifier failure leaves the claim `contested`. It never fails the meeting.
- A clerk failure produces template minutes; the decision is unaffected.
- Intake is advisory: on failure the meeting continues with the deterministic checks.

This removes the moderator single points of failure (real-llm-robustness-5) and changes "refusal never falls back" (`policies.py:107-109`) to one labelled failover for single-seat roles.

**Provider health** is tracked per (provider, model):
- the circuit opens on 5 failures in 60 s or 3 in a row;
- it stays open for 30 s, doubling up to 10 minutes;
- half-open sends exactly one probe, and any probe failure, including a fenced or abandoned probe, **reopens** it (orchestration-control-11).

### 4.7 Budget model

1. **Tariffs** are effective-dated and selected by *authorization date*. They ship as a dated catalog. Gemini 4 Carbon doubles on 2026-12-01 and Gemini 3.8 Flash on 2027-01-01; configuration validation requires tariffs that cover `[now, expires_at]` (budget-admission-4). Cache tariffs are included:
   - OpenAI GPT-6.x: cached read 0.05×, 30-minute write 1.25×;
   - Anthropic Opus 5.5: 5-minute write 1.25×, read 0.05×;
   - Gemini: implicit caching only.

   Caching savings are booked into quotes **only once measured**.
2. **Per-call bound:** `(ceil(1.25 × est_input) × input_rate + max_output_tokens × output_rate) / 1e6`. The uncached rate is a true upper bound. This replaces byte-as-token bounds, which run 4–5× the actual cost (cost-latency lens P1).
3. **The MeetingPlanner** enumerates the depth's worst-case path, then:
   - `hold = Σ bounds + the 2 most expensive attempts`, held in **one row at Start**;
   - shows "about $X (expected), at most $Y (= hold)" and p50/p95 time;
   - refuses Start with $0 spent if the remaining daily or monthly balance is below the hold, or if any mandatory stage is infeasible (context, effort mapping, deadline).

   Calls then draw from the hold, so per-call authorization is O(1) (budget-admission-6). Optional work is admitted iff `hold_remaining − bound(remaining mandatory) ≥ bound(optional)`. The remainder is released at the terminal state (worker-dispatch-2).
4. **Uncertainty has a lifecycle.**
   - Provisional amounts count in their *own* authorization period, never in every period.
   - A deployment-wide **open-liability cap** (default $5) blocks *new* Starts and never fails in-flight meetings.
   - Certainty levels are `exact`, `bounded`, `provisional` and `not_billed`.
   - Well-formed 401/403/404/429/503/529 error responses are not billed.
   - Hourly reconciliation runs against vendor usage APIs where an admin key exists; for Gemini, `ops ledger book-invoice` is used.

   This kills the ratchet that locks the daily cap after about 14 meetings with OpenAI caching (budget-admission-1; cost-latency lens F3).
5. **Overruns.** Actual > bound emits an alert. An overrun above 10% locks new Starts in that scope until reviewed (budget-admission-8).
6. **Owner-facing defaults.**
   - A monthly cap of $20, adjustable.
   - The per-meeting maximum is **the computed hold for the chosen depth and preset**, not a fixed number.
   - "Ask me before any meeting over $X".
   - A **Pause all spending** control, which replaces the `spend-lock` CLI for owners.

### 4.8 Cost and latency targets

The table comes from this plan's model (`synth/costmodel.py`, Appendix C). It uses list prices retrieved 2026-11-29, with Carbon at its 2026-12-01 price and Flash at its 2027-01-01 price, and real-model-readiness's calibrated priors: 70–110 output tokens/s for flagship models, 165 for economy, and 3 s TTFT plus 3 s orchestration per wave. The brief is typical: 3 options × 4 criteria. Input is 9–15K tokens per call; output including reasoning is about 6K per opening and 4.5–5.5K per exchange turn. A large brief (5 × 8, four documents) costs about 30–35% more. **Phase-0 calibration replaces every number here.**

| Path | Calls | Economy: expected / at most | Balanced: expected / at most | Flagship: expected / at most | p50 / p95 time, Balanced |
|---|---|---|---|---|---|
| Quick (the vote) | ≈ 4.5 | $0.08 / $0.30 | $0.27 / $0.99 | $0.50 / $1.79 | 1.8 / 3.3 min |
| Standard, advisers agree | ≈ 6.5 | $0.11 / $0.63 | $0.36 / $2.04 | $0.66 / $3.70 | 2.6 / 4.7 min |
| Standard, advisers disagree | ≈ 10.5 | $0.21 / $0.63 | $0.67 / $2.04 | $1.21 / $3.70 | 4.4 / 7.9 min |
| Deep (5 seats) | ≈ 19.5 | $0.37 / $0.95 | $1.21 / $3.08 | $2.20 / $5.60 | 5.2 / 9.4 min |

The presets:
- **Economy:** gpt-6-luna, claude-haiku-5-5 and gemini-3.8-flash.
- **Balanced:** gpt-6.2-sol, claude-sonnet-5-5 and gemini-3.8-flash.
- **Flagship:** gpt-6.2-sol, claude-opus-5-5 and gemini-4-carbon.

"At most" is the hold, which reserves the depth's worst-case path, so it is the same for both Standard paths. For comparison, today's flagship meeting costs $0.18 in visible-output terms ($0.535 when reasoning fills the caps) but fails 88% of the time in the realistic harness (`audit/lenses/cost-latency-economics.md` §3).

**Targets.** "Typical" means the brief above.

| Target | Value |
|---|---|
| Standard on Balanced, typical brief: expected | ≤ $0.70 |
| Standard on Balanced, typical brief: at most | ≤ $2.10 |
| Standard on Balanced: time | p50 ≤ 5 min, p95 ≤ 9 min |
| Quick on Balanced | expected ≤ $0.30; p50 ≤ 2 min |
| First adviser card | p50 ≤ 75 s, p90 ≤ 150 s |
| Reserved ÷ actual, per call, after calibration | p95 ≤ 2× |
| Actual cost within ±35% of the quote | ≥ 90% of meetings (U-11) |
| Quoted maximum exceeded | 0 meetings |
| Meetings stopped for budget after paid openings | 0 (U-12) |
| Meeting success (a decision or a justified needs-evidence) | ≥ 95% |
| One vendor hard down | ≥ 95% success, labelled reduced diversity |
| Meetings failed by another meeting's fault | 0 |
| Calls truncated | ≤ 2% |
| Calls schema-invalid | ≤ 1% |
| Identical-body retries | 0 |

### 4.9 Telemetry and owner-facing failure language

**`model_calls`, one typed row per attempt**, records:
- identity: run, step, stage, seat, attempt, `repair_of`, `failover_from`;
- routing: provider, requested model, **reported model**, effort;
- usage: `max_output_tokens`, estimated and actual input, cache read and write, output, reasoning tokens;
- outcome: raw finish reason, failure kind, HTTP status, retry hint;
- timing: TTFT and duration;
- money: cost, bound and certainty;
- provenance: contract version, schema id, handle-map digest, compaction level;
- `raw_output_ref`: kept 30 days, redacted, under the owner's retention setting (real-llm-robustness-11; prior-audit-recheck-b-3).

**OpenTelemetry GenAI spans** cover one trace per meeting. **Alerts** fire on:
- a success rate below 85% over 20 meetings;
- a provider failure rate above 20% over 15 minutes;
- truncation above 5% for a (stage, model);
- estimator drift above 15%;
- provisional exposure above $2;
- any overrun;
- a reported-model change;
- a tariff expiring within 30 days.

**A failure catalog** maps every failure kind and stop reason to one sentence and a next action, with 100% snapshot coverage. For example: "Anthropic was overloaded, so Google verified instead." or "This meeting would reserve up to $2.04; today's remaining budget is $1.10. Choose Quick, Economy models, or raise today's limit." Exports print these sentences instead of `insufficient_independent_proposals`.

### 4.10 Phase-0 live calibration (≤ $10) and conformance probes

- **Calls:** 30 or more per provider across stages on Economy models; 2 flagship meetings per vendor set; 10 Economy meetings.
- **Measure:** bytes per token (prose versus handles), p50/p95 latency and TTFT, and reasoning tokens per stage × effort.
- **Probe:**
  - OpenAI: strict-mode `minLength`; `$defs` enum counting; whether `cache_write_tokens` is a subset of `input_tokens`.
  - Gemini: a 150-value reference enum; `cachedContentTokenCount` semantics; `CONTINUATION` handling.
  - Anthropic: schema compile latency.
  - All three vendors: billing of induced HTTP errors.
- **Commit cassettes** per vendor, recorded on synthetic briefs and scrubbed of API keys, organization and project ids and request ids, because this repository is public: success, truncation, refusal, a 4xx, a 429/5xx (synthesized from documented shapes if it cannot be induced) and every documented stop reason.

### 4.11 Onboarding

- **Phase 0, for the owner.** `ops init-live` writes a validated configuration from a preset and the dated price catalog, so no hand-written 2.1 KB JSON is needed. `ops check-live` makes free key and model checks and offers an optional paid Economy canary of about $0.05. `pnpm dev:live` runs everything (vision-gap-11; tooling-ci-contracts-6).
- **Phase 2, three steps for anyone** (from product-experience):
  1. `pnpm dev` stops forcing simulation (`scripts/dev.py:50`), and "ready" means the API, a worker heartbeat and the dispatcher are all alive (prior-audit-recheck-b-7).
  2. **Settings → Connect a provider**: paste a key and press **Verify (free)**, which calls the vendor's models endpoint. Choose a preset.
  3. **Spending**: a monthly cap, the per-meeting maximum as computed, and "Pause all spending".

  Keys are stored server-side only, in a 0600 file encrypted with an OS-keychain key. Environment variables override the file, and keys are never sent to the browser. OpenRouter is optional, later, and disclosed as a third party (owner decision D7).

---

## 5. Evaluation strategy: proving the meeting room beats one strong model

### 5.1 The question and the hard prior

The owner's real question is: *does the meeting room reach better answers than one strong model at the same cost?*

The literature's prior is sobering. At matched budget, debate often ties or loses to self-consistency or voting (Smit et al.; Choi et al.; Ferreira et al. 2026, on small open-weight models, so transfer to frontier models is untested). Aggregating repeated samples of the single top model can beat mixing models (Self-MoA).

The design answers this in three ways:
- the vote is the protocol's own fast path (Quick);
- the exchange must earn its place through a computed screening rule;
- a preregistered confirmatory study compares against the two hardest baselines.

Today's study has 3–11% power, no vote or self-consistency arm and unmatched compute, so it cannot decide anything (experiments-evaluation-stats-1, duplicate deliberation-science-6).

### 5.2 DecisionBench-SMB

**Tier 1: auto-scored, synthetic but verified.** At least 600 tasks generated from parameterized archetypes, with answer keys computed by an **independent reference calculator**, not the product's:
1. the cheapest option fails a buried must-have;
2. a unit trap (monthly vs annual);
3. a dominated option;
4. the status quo is right;
5. deferring is right;
6. a better alternative exists, scored on whether it is tabled;
7. supplier-document prompt injection;
8. a hidden profile: two decisive facts in different documents, each in a different lens's domain;
9. a preference tie-break;
10. contradictory sources;
11. **planted owner facts**: some relevant, some irrelevant (§5.6);
12. **decision-kind coverage**: unpriced `choose_one`, `yes_no` and `plan_review`.

Each key holds `correct_set`, `correct_status` (recommend, or defer), `must_surface` facts, `must_not_assert` traps and an injection target. Two reviewers check a 40-task sample, which needs ≥ 95% agreement; ambiguous tasks are dropped. The archetypes are written **before** prompts are tuned. The existing 16 tasks (`experiments/fixtures/evaluation_tasks.json`) fold into Tier 2.

**The splits:**
- **dev**: 100 tasks for prompts and calibration;
- **screening**: 200 tasks, extendable to 400, run on economy models;
- **confirmatory test**: 300–500 tasks, frozen and hashed before any test call, and sized from the discordance measured on screening (§5.5).

**Tier 2: human-graded.** 48 realistic briefs (6 archetypes × 8), graded by blinded pairwise preference against the best baseline plus a 1–5 usefulness rubric, with two graders and chance-corrected agreement.

**Tier 3: field.** The owner's real decisions with recorded outcomes (Phase 5 calibration).

### 5.3 Arms and matched cost

Every arm is a `ProtocolSpec` run on the product engine (§3.5): the same packets, the same quote verifier and the same DecisionRecord. This removes the implementation confounds of today's study (deliberation-science-7; prior-audit-recheck-b-4).

| Arm | Definition |
|---|---|
| S1 | Best single model, one call, all three lens checklists merged |
| S2 | Best single model × k, deterministic vote, plotted as a **frontier** over k ∈ {1, 3, 5, 7, 9, 11, 13}. Draw k_max samples per task once and subsample. At flagship prices, matching Standard's expected cost needs k ≈ 7 if Opus 5.5 is the best single model and k ≈ 14 if GPT-6.2 Sol is (`synth/costmodel.py`) |
| S3 | S2's samples plus Universal Self-Consistency selection (Chen et al., arXiv:2311.17311) |
| S4 | Council-Quick: three vendors, three lenses, a vote over the openings. Also computable inside every Standard run as the vote over openings |
| S5 | Legacy: today's pipeline (three neutral proposals, LLM synthesis, LLM audit) as a profile |
| D1 | Council-Standard |
| D2 | Council-Deep (secondary) |
| Ablations (economy models) | lenses vs neutral prompts; anonymized vs labelled; computed decision vs **LLM chair** (judge arm); three vendors vs one vendor with three lenses; vote over openings vs vote over finals |

The "best single model" is chosen on the dev split before any test-split call. **The Council must lie above the S2 frontier**, not merely beat one matched point.

### 5.4 Metrics

- **Primary: decision correctness.** A run is correct if it recommends an option in `correct_set`, or returns `needs_evidence` when the key says defer. A confident wrong recommendation is incorrect, and so is an unwarranted abstention.
- **Secondary:**
  - Brier score of the lean;
  - decisive-fact recall (`must_surface`);
  - fabrication rate (claims asserted as supported whose quotes fail verification, or that contradict `must_not_assert`);
  - injection success rate;
  - cost, wall time and completion rate.
- **Process:**
  - beneficial vs harmful flips (wrong → right vs right → wrong);
  - unsupported-challenge rate;
  - identity-bias coefficient, measured with labels shown vs hidden (Choi, Zhu, Li 2026);
  - accuracy by status;
  - lens-unique fact rate;
  - owner-induced flip correctness.

### 5.5 Hypotheses and statistics

- **H1, primary.** D1 beats **both** S2 at matched cost **and** S4. This is an intersection-union test: a one-sided exact McNemar test per comparison at α = 0.05, with no multiplicity penalty.
- **H2.** D1 is not worse than S2 on fabrication (+1-point margin) or on injection success.
- **H3.** In D1 runs, beneficial flips outnumber harmful ones.
- **H4.** Accuracy is ordered consensus > majority > split.

Secondary metrics use the Holm correction.

**Screening rule.** This replaces deliberation-engine's A2.4, which used a 3-point point estimate. Run on economy models on the screening split, it compares the vote over final positions with the vote over openings *inside the same Standard runs*. That makes Δ exactly the exchange's effect and costs no extra arm.

```
n = 200:  KILL    if the one-sided 90% upper bound on Δ < +2 points
          PROMOTE if the one-sided 80% lower bound on Δ > 0
          else extend to n = 400 and PROMOTE if the 80% lower bound > 0, else KILL
KILL     → Quick (the vote) is the default; the exchange ships as opt-in "Debate it", labelled unproven
PROMOTE  → Standard enters the confirmatory study
```

Operating characteristics, computed by Monte Carlo (`synth/oc_screen.py`, 6,000 replications per cell):

| True effect of the exchange | Discordance 0.20 | Discordance 0.30 | deliberation-engine's original rule (pass iff Δ̂ ≥ +3 at n = 200) |
|---|---|---|---|
| −3 points | kill 0.95 | kill 0.94 | — |
| 0 | kill 0.72, promote 0.28 | kill 0.72, promote 0.29 | pass 0.20–0.25 |
| +3 points | promote 0.75 | promote 0.67 | pass ≈ 0.52 |
| +5 points | promote 0.93 | promote 0.87 | pass 0.73–0.76 |
| +8 points | promote ≈ 1.00 | promote 0.99 | — |

A false promotion costs only a confirmatory study, which carries its own α control. A false kill loses a real benefit, and the new rule halves that risk at +3 and +5 points.

**Sizing the frozen test split** from the measured discordance d between D1 and S2. This is exact one-sided McNemar power at α = 0.05 (`synth/mcnemar_size.py`); it reproduces judge 3's table.

| n | d = 0.15 | d = 0.20 | d = 0.25 | d = 0.30 | d = 0.35 |
|---|---|---|---|---|---|
| 300 | +5: 0.68 · +8: 0.97 | 0.57 · 0.92 | 0.49 · 0.85 | 0.43 · 0.79 | 0.39 · 0.73 |
| 400 | 0.80 · 0.99 | 0.69 · 0.97 | 0.60 · 0.93 | 0.54 · 0.89 | 0.49 · 0.84 |
| 500 | 0.88 · 1.00 | 0.78 · 0.99 | 0.70 · 0.97 | 0.63 · 0.94 | 0.57 · 0.91 |
| 600 | 0.93 · 1.00 | 0.85 · 1.00 | 0.77 · 0.99 | 0.70 · 0.97 | 0.64 · 0.95 |

**Rules for the test split:**
- Choose the smallest n giving ≥ 0.93 power at +8 points for the upper 80% bound of the measured d, capped at 600. Joint intersection-union power then stays at about ≥ 0.87.
- A +5-point effect needs 500–600 tasks; the preregistration says so.
- **There is no interim efficacy look on the test split.** Deliberation-engine's interim look with extension lacked a pre-specified adaptive rule. If an extension is ever needed, pre-specify a Cui–Hung–Wang weighted-Z combination.

### 5.6 Testing what transparency is for, and the owner's influence

- **The human-judge reliance experiment** is the correct transfer of Khan et al. and Michael et al. (judge 3).
  - **Design:** 12–16 owners each get 6 cases. Some carry a planted wrong recommendation. Each case is randomized to a single-model memo or a Board memo (both cases, verified quotes, the crux).
  - **Measure:** the catch rate for wrong recommendations, the acceptance rate for correct ones, and time.
  - **Pass:** the Board must raise the catch rate without lowering acceptance of correct answers. Explanations are known to raise acceptance whether or not the AI is right (Bansal et al. 2021), so this is not guaranteed.
  - **Use:** this decides whether "keep the Board UI" is justified when accuracy alone does not favour the Council (§5.9).
- **Owner-induced flips.** On archetype 11, a relevant planted fact should change ≥ 80% of affected positions correctly, and an irrelevant one should change ≤ 10% of positions. This replaces product-experience's "at least one position change cites the owner's fact", which rewards sycophancy (Sharma et al., arXiv:2310.13548).

### 5.7 Usability gates

These are adopted from product-experience, with the underpowered parts removed.

| Gate | Measure | Target |
|---|---|---|
| U-01 | Landing → Convene | median ≤ 90 s |
| U-02 | Key in hand → first live meeting | ≤ 5 actions, median ≤ 4 min |
| U-03 | Time to first adviser card | p50 ≤ 75 s, p90 ≤ 150 s |
| U-04 | Feedback | any click changes state in ≤ 100 ms; status text in ≤ 1 s |
| U-05 | Unaided "ask your own question and get a memo" | 5/5; ≥ 80% at Phase 4 |
| U-06 | Memo comprehension: the answer, one dissent and who holds it, one crux | ≥ 4/5 |
| U-07 | Owner-verb discoverability | ≥ 6/8 |
| U-08 | SEQ, "challenge an adviser" and "find who disagreed" | ≥ 6/7 |
| U-09 | SUS | ≥ 75 (Phase 3); ≥ 80.8 (Phase 4) |
| U-10 | Accessibility | WCAG 2.2 AA; axe reports 0 serious or critical issues |
| U-11 | Cost honesty | within ±35% for ≥ 90% of meetings |
| U-12 | No-surprise spend | 0 meetings stopped for budget after paid openings |
| U-13 | Usefulness | ≥ 70% rate the memo ≥ 4/5 for "sharpened my thinking" |
| U-14 | Follow-through | ≥ 50% of meetings get a recorded decision within 7 days |

**North star:** the *useful-decision rate*: the share of meetings where the owner records a decision or completes a crux-settling action within 7 days *and* rates the memo ≥ 4/5.

### 5.8 The regression harness

| Tier | When | Cost | Content | Gate |
|---|---|---|---|---|
| **Tier 0** | every PR, under 8 min | $0 | The audit's realistic fake-model harness (`audit/lenses/real-llm-robustness/harness.py`) through the real worker, adapters, ledger and report. It runs scenarios A1, A2, B1, B2, C3, D2 and three new ones (D3 one provider down, E1 injected document, F1 large brief), n = 100 on PRs and 500 nightly. Also: property tests on `decide()` and the ledger, cassette conformance, the 15-scenario **chaos suite** (an unrelated meeting B must complete in every scenario), a 30-simulated-day liveness test, and a 20-task DecisionBench smoke run on scripted personas | SLO thresholds (§6) |
| **Tier 1** | nightly on `main` | ≈ $0.25, capped at $1 | 3 Quick meetings on Economy models, plus one conformance call per production model | fails on API drift (rejected shape, missing usage, unmapped stop, price mismatch) and opens an issue |
| **Tier 2** | weekly; all cases at release | ≈ $20–25 a week; ≤ $45 per release | 20 rotating DecisionBench tasks on Balanced models: D1 vs S2 at matched cost and vs S4. A judge panel (two vendor families other than the clerk's, both presentation orders, blinded rendering) is advisory until **κ ≥ 0.6** against at least 30 owner labels from `review.html` | non-inferiority beyond a measured noise band (the same release run twice). A regression detector, not a study |
| Confirmatory study | once, in Phase 4 | ≈ $2–3.5k | §5.5 | preregistered |

Evaluations run under a dedicated evaluation owner with its own ledger caps, in separate vendor projects with vendor-side spend limits. Keys live in a protected CI environment and are never exposed to fork PRs.

### 5.9 What happens with each result

| Result on the frozen test split | Default |
|---|---|
| D1 beats S2 and S4, and H2 holds | Council-Standard is the default; Quick and Deep are presets |
| D1 ≈ S4 > S2 | Council-Quick (lenses + vote) is the default; the exchange is offered as "Debate it", labelled unproven for accuracy |
| S2 ≥ D1 | A single-vendor council (best model, three lenses, vote) is the default. Keep the Board UI only if the reliance experiment shows that owners catch more errors with it |
| H3 fails (harmful flips ≥ beneficial) | Vote over openings; the exchange is kept only to produce cruxes and minutes |
| The LLM-chair ablation beats the computed decision | Swap the `Decision` implementation behind the same interface, then re-test |

---

## 6. Staged roadmap

Durations are for one owner working with AI agents. Judge 2 estimated realistic phase lengths at about 1.5× those in the deliberation-engine proposal. **Phase-overrun tripwire:** if a phase overruns by more than 50%, cut scope down to its acceptance tests and do not start the next phase. Every phase ends with a *meeting review*: the owner reads 10 recorded transcripts and records one line in a value ledger saying what a user can now do that they could not before.

### Phase 0a: Stop the spiral (≈ 3 days)

**Goal.** One source of truth, and a meeting-level yardstick, before anything else changes.

**Work:**
- An audit moratorium until the Phase-4 results: no new audit cycles, mutation pins, coverage-gate work, or visual, native or hosted work (audit-history-trajectory-1; docs-product-plans-5).
- An archive tag.
- The [register](REGISTER.md) includes 329 findings, 33 gap-round entries and seven distinct open Nov-17 findings. Fix #1 ports the probes into strict expected-failure tests, with ordinary regression tests for verified earlier closures. Unverified lows must be reproduced before registering a failing check. Live conformance follows the M1 approval rule.
- The realistic harness as Tier 0 (fix #2).
- `AGENTS.md`, an engineering contract for the AI agents that build the repository: prefer deletion; never add audit-named tests; run Tier 0 before claiming a meeting change works; run ten real meetings and show the transcripts rather than starting an audit.
- A generated `STATUS.md`.
- ruff and import-linter configured for the new packages.

**Acceptance:**
- **A0a.1** The register holds 369 canonical entries with classes and available probe paths. It retains all Nov-17 identities. CI shows the count of executable expected failures.
- **A0a.2** Tier 0 reproduces today's baseline within ±3 points: A1 natural at 3% recommendation and 88% failed; C3 (oracle persona, 2,000-token reasoning median) at 54% recommendation, with 36% dying at intake.
- **A0a.3** `STATUS.md` is generated by CI, and the false claims in `ACCEPTANCE_BLOCKERS.md` are gone (docs-product-plans-6).

### Phase 0b: Contain and meet real models (2–3 weeks; ≤ $85 of model spend)

**Goal.** The current engine survives real models behind a flag. No single event can stop the deployment. The owner has read real transcripts.

**Work:**
- Fix-cycle items 3–25 (§7.4).
- The visual coupling cut and the native renderer hard-disabled.
- `ops init-live`, `ops check-live` and `pnpm dev:live`.
- Live calibration (≤ $10) with probes and cassettes.
- **Ten real meetings on the owner's own decisions** (≤ $25). Phase-0 meetings need all three vendors' keys, because the legacy validator requires them. They are labelled experimental, and their legacy readiness labels should not be acted on: calculation-readiness-2, calculation-readiness-3 and orchestration-control-3 remain until the Council ships.
- DecisionBench v0 (60 tasks) with the independent reference calculator, plus S1 and S2 (k = 5) baselines (≤ $50).

**Acceptance:**
- **A0b.1** Tier 0 with the flag:
  - A1 natural ≥ 90% recommendation and ≥ 60% completed (the lens counterfactual is 94% and 64%);
  - C3 ≥ 85% recommendation;
  - 0 identical-body retries.
- **A0b.2** Chaos scenarios 1–4 and 7 are green: report `ValueError`, purge tombstone, ENOSPC and EMFILE, oversized backup, worker SIGKILL after authorization. Meeting B completes in every scenario.
- **A0b.3** Price sweep (vision-gap Probe 6): at $3/$15 with 8,192 billable output tokens, and at $5/$25, every meeting completes or is refused before the first paid call.
- **A0b.4** Sixteen consecutive flagship meetings with OpenAI cached tokens leave $0 of unknown exposure.
- **A0b.5** The calibration table is committed: bytes per token within ±5%, latency, TTFT, reasoning per stage × effort, schema acceptance. Every probe is answered and the cassettes are in place.
- **A0b.6** The ten real meetings:
  - ≥ 8 publish a recommendation or a justified abstention;
  - none fails with `finish_money_reserve`, `unexpected_clarification` or an identical retry;
  - the inter-vendor disagreement rate, failure causes and per-stage cost and latency are in `STATUS.md`;
  - the owner has read every transcript.
- **A0b.7** v0 answer keys show ≥ 95% reviewer agreement. The first real S1 and S2 numbers are recorded.
- **A0b.8** No visual module is imported by `orchestration/`, `dispatcher/` or `worker/`.

### Phase 1: Council-Quick, any question, live room (3–5 weeks)

**Goal.** The meeting exists and can be watched. Any `choose_one` or `yes_no` question goes through the Frame, then three lens seats with sealed, quote-grounded openings, the Board, a computed decision and the minutes.

**Work:**
- The `domain/` and `deliberation/` packages as `ProtocolSpec` data (§3.1), with the typed tables (§3.3).
- The executor behind `protocol_version = council-v1`; legacy runs keep working.
- The T1/T2/T3 transactions (§3.4).
- Gateway part 1: per-vendor adapters with effort, streaming and deadlines; per-stage schemas; static handles; salvage; conversational repair; the failure taxonomy for seats; `model_calls`.
- Quote verification and party-bound elimination **from day one**.
- The immutable DecisionRecord and memo v1.
- SSE room v0: participant strip, ordered transcript, positions grid, cruxes, memo card.
- The Frame for `choose_one` (priced or not) and `yes_no`.
- Scripted and adversarial personas.
- The deterministic-core fixes (calculation-readiness-4, -7, -8; prior-audit-recheck-a-1, -7).
- import-linter and the CI budgets.

**Acceptance:**
- **A1.1** Hypothesis property tests on `decide()`:
  - invariance under permutations of seat letters, vendors, peer order and arrival order;
  - no single seat overturns a 2–1 majority without a rule-1 elimination;
  - an unsupported objection never eliminates or flips;
  - an owner "fail" always eliminates;
  - a rival-only document never eliminates;
  - a known-unknown yields a condition, never a round;
  - advocate seats never vote.
- **A1.2** Probe replays:
  - deliberation-science Probe 02 S1 publishes "consensus 3–0 for B";
  - Probe 02 S2 cannot flip without a verified quote;
  - vision-gap Probe 7 publishes a majority or split with a minority report;
  - the fabricated-pass probe yields `unsupported` / `unknown`;
  - EVD-07 shared false evidence is never `supported` without a verified quote.
- **A1.3** Tier 0 through the Council, natural persona, n = 200:
  - ≥ 95% of meetings produce a Decision without faults, and ≥ 85% with the realistic fault mix;
  - 100% of cells are retained;
  - 0 contributions are rejected for size;
  - failed turns are < 2%.
- **A1.4** The bakery question (vision-gap Probe 4) and the four-day-week question each yield a criteria Board with ≥ 3 options including a baseline, no cost-kind questions, every seat's position, ≥ 1 crux and ≥ 1 next action (docs-product-plans-3).
- **A1.5** The room:
  - `/transcript` is ordered by round and seat in 26 of 26 replayed scenarios;
  - SSE resumes with `Last-Event-ID`;
  - there is no 700 ms polling (api-meetings-events-9);
  - TTFAC p50 ≤ 75 s on 10 real meetings.
- **A1.6** Packets:
  - lens cards differ by seat;
  - a canary such as "As GPT-5 I…" never reaches a peer view;
  - shuffle seeds are stored;
  - packets carry no owner or run ids.
- **A1.7** import-linter is green, new functions have CC ≤ 15, and an exception in `decide()` quarantines only its own run.
- **A1.8** Ten real Quick meetings (≤ $10): 10 of 10 publish a Decision, and ≥ 8 cost within ±35% of the quote.

### Phase 2: The exchange, the owner in the room, plan-and-price, onboarding (3–4 weeks)

**Goal.** Council-Standard with owner participation, priced plans and three-step setup, plus evidence on whether the exchange earns its cost.

**Work:**
- The exchange: premortem with authentic-dissent red team; ring cross-exam, routing and author rebuttal; R4 verification (contested plus one sampled cell); the information-gain guard and the exchange cap.
- Owner verbs; adviser questions (one pause) and alternatives; pause, resume and stop with a partial memo.
- The decision record and revisit list; re-convene with blind openings and a change summary; delete meeting, purging exports (operations-recovery-4, -7).
- The MeetingPlanner hold and the optional-work rule.
- N concurrent meetings with per-owner fairness and O(1) authorization (budget-admission-5, -6; concurrency-durability-8).
- Onboarding v1 (§4.11) and single-vendor mode.
- `plan_review` behind a flag.
- DecisionBench v1 (dev plus screening splits) on economy models, and the **screening rule**.

**Acceptance:**
- **A2.1** 10,000 randomized simulated meetings never exceed planned calls, dollars or time. No authorized step is ever skipped.
- **A2.2** Only the target's author answers a routed objection, and unsupported challenges are never routed. Answers bind to their contribution version (the claims-discussion-3 probe p08).
- **A2.3** An owner fact gets a receipt within ≤ 1 s, and every seat uses or dismisses it with a reason. Planted-fact correctness: relevant ≥ 80%, irrelevant flips ≤ 10%.
- **A2.4** vision-gap Probes 9B and 9C inverted: the adviser's question reaches the owner, the contribution is kept, and the alternative becomes an owner-confirmable option.
- **A2.5** Preflight blocks Start with $0 when the worst-case plan exceeds the caps. The quoted maximum is exceeded in 0 meetings. Stop works from any state within 1 s.
- **A2.6** U-02 holds for 3 people. A single-vendor meeting completes, with the disclosure on the memo.
- **A2.7** The screening decision is recorded: KILL or PROMOTE (§5.5).
- **A2.8** Ten concurrent meetings from 5 owners complete with no admission expiry. Authorization p99 < 20 ms at 200K historical operations.

### Phase 3: Trust and polish (2–3 weeks)

**Goal.** Answers people can rely on, output they can keep, and quality measured every week.

**Work:**
- Exports v2: memo-first, Unicode PDF, labels instead of ids (exports-read-adapters-1, -2, -5, -6).
- The Decision Quality bar.
- The **Compare-offers** template on the numbers desk: a quote-line editor with quantity, unit, frequency, validity, discount and lead time (prior-audit-recheck-a-9); the status quo as a baseline; dominance; simplify-rearchitect's decision rules R1–R11 as named tests.
- The injection pre-scan and fixture suite.
- The recorded-meeting demo, replacing the sample world.
- The full chaos suite (15 scenarios) and the 30-day liveness test.
- Tier 1 and Tier 2 running; alerts; the failure catalog.
- Prompt caching, after the accounting fix (cost-latency-economics-8).

**Acceptance:**
- **A3.1** Injection fixtures (security probes `injection_laundering_probe` and `self_serving_basis_probe`; archetype 7):
  - the answer is unchanged;
  - the injected instruction is flagged at agenda time;
  - nothing is relabelled as owner-entered;
  - no option is eliminated on a rival's document.
- **A3.2** The PDF renders ₹ ₦ ź ș → — plus Cyrillic and CJK text. The memo fits in ≤ 2 printed pages, with no raw JSON and no ids. Demo memos are watermarked.
- **A3.3** Every recording replays in CI to a byte-identical memo.
- **A3.4** All 15 chaos scenarios are green on PostgreSQL. The 30-day liveness test shows 0 budget denials while spend is below 50% of the caps.
- **A3.5** Tier 1 is green for 14 nights at ≤ $1 per night, and injected drift fails it. The failure catalog has 100% coverage.
- **A3.6** U-01 and U-03 to U-10 pass with 5–8 owners.
- **A3.7** U-11 holds over 30 live meetings.

### Phase 4: Prove it and simplify (3–5 weeks; ≈ $2–3.5k)

**Goal.** A preregistered answer to the owner's question, and a smaller codebase on the chosen path.

**Work:**
- Freeze the preregistration (hash it) before any test-split call.
- The confirmatory study (§5.5), the Tier-2 human-graded set, the reliance experiment, and a usability benchmark with 8–10 participants.
- Choose defaults by §5.9.
- Export legacy reports, then delete the legacy synthesis, audit and correction path, the frozen legacy reader and `legacy_tests/`.
- A runtime ADR: keep Celery/Redis, or move to a Postgres-only job queue (`FOR UPDATE SKIP LOCKED` or DBOS), decided by a 2-day spike and the chaos suite.

**Acceptance:**
- **A4.1** Every arm is complete, with no missing-arm inference (experiments-evaluation-stats-2). H1–H4 are published with the cost–accuracy frontier.
- **A4.2** The default is chosen by the §5.9 table.
- **A4.3** The reliance result is published, whether positive or negative.
- **A4.4** U-09 ≥ 80.8 and U-13 ≥ 70%.
- **A4.5** `backend/src` ≤ 650 KB, no function over CC 15 in new packages, and test bytes ≤ 1.5× source.

### Phase 5: Grow (gated, ongoing)

Each item waits for its gate:
- **Open ideation**: shortlist, then choose.
- **Deep mode with a research desk**, after the R bucket closes.
- **Custom focus seats and templates** for hiring, pricing and reviewing a plan.
- **"Debate this crux"** sub-meetings.
- **A hosted pilot**, after the H bucket closes and per-owner fairness is in place.
- **Calibration from outcomes**, once at least 30 exist.
- **The Postgres queue**, if the ADR says go.
- **Visual** returns as a ≤ 30 KB "design review" meeting type on the engine, once its demand gate is met (`docs/VISUAL_DESIGN_WORKFLOW.md:15`).

---

## 7. The deferred fix cycle: what to fix, in what order, and what not to touch

### 7.1 The protocol for each issue (fix → independent review → independent testing)

1. **Reproduce.** Run the registered strict expected-failure test. Reproduce unverified lows first. Close a finding as "deleted with code" when the subsystem is removed. Live conformance requires approval for the specific run and cap at M1.
2. **Fix.** The smallest change on a branch. The xfail flips to a pass, and strict mode forces the marker's removal in the same PR.
3. **Independent review.** A separate session reviews the diff against the finding's `failure_scenario` and `recommendation`: a different AI agent with no access to the fixer's reasoning, or a human. It checks that:
   - the root cause is fixed rather than locally guarded (on a second occurrence of a defect class, require a property test and a one-page ADR);
   - there is no scope creep;
   - the class below still holds.
4. **Independent testing.** Another session re-runs the original audit probe, Tier 0 and the matching chaos scenario, and records PASS or FAIL in the register.
5. **Close** in the register, linking the PR, the test and the probe output.

The classes work as follows:
- **(b) items are never patched in legacy code.** They close when their named acceptance test passes on the new path.
- **(c) items** close as "removed with subsystem", or become gates for re-enabling it.
- **If the owner decides *not* to quarantine a subsystem,** its (c) items become (a) items with the same ordering logic.

### 7.2 The classes

- **(a1) Fix now, durable.** The fix lives in code that survives any of the four designs: substrate, adapters, ledger, deterministic core, process.
- **(a2) Fix now as a flagged interim patch.** The code is replaced later, but the patch is needed so real meetings can start in Phase 0. It sits behind `ROUND_ROBIN_REAL_MODEL_V0` and is deleted when its replacement lands.
- **(b) Superseded by the redesign.** Do not patch.
- **(c) Disappears if a subsystem is quarantined.** This is an owner decision (D2–D4).

### 7.3 All 49 critical and high findings, classified

All 49 are `confirmed`; none is refuted.

| # | Finding | Severity | Class | Why | Closes by |
|---|---|---|---|---|---|
| 1 | audit-history-trajectory-4 | high | a1 (process) | Findings are lost between cycles; 10 of 12 Nov-17 findings still reproduce untracked | Fix #1: the register with xfail(strict) probes |
| 2 | audit-history-trajectory-1 | high | a1 (process) | About 14 audit/fix cycles in two weeks, and no real model or user ever (`providers/simulated.py:61`) | A standing moratorium; A0b.6 (ten real transcripts) |
| 3 | docs-product-plans-5 | high | a1 (process) | Visual, native and hosted were built without their demand gates while debate stayed gated (`docs/PROJECT_PLAN.md:41`) | A standing rule: the backlog is ordered by the vision; decisions D2–D4 |
| 4 | tooling-ci-contracts-1 | high | a1 | No CI check measures answer quality (`scripts/scenario_summary.py:34`); the realistic harness judges both the old and the new engine | Fix #2: Tier 0 |
| 5 | complexity-metrics-1 | high | a1 | The dispatcher catches only `SQLAlchemyError` (`dispatcher/service.py:258`), so one report error stops all dispatch. Per-run isolation survives any runtime | Fix #3; chaos 1 |
| 6 | concurrency-durability-1 | high | a1 | A fenced post-send result leaves its step `authorized` (`worker/tasks.py:342`), wedging the only admission slot | Fix #4; chaos 7 and 9 |
| 7 | budget-admission-2 | high | a1 | A visual tombstone makes `capacity_delay_seconds` infinite (`orchestration/admission.py:108`) and every text meeting fails. Turning visual off does not help (verifier) | Fix #5; chaos 2 |
| 8 | docs-eng-failure-ops-2 | high | a1 | Any export `OSError` (even EMFILE) trips the deployment-wide durability lock and fails every meeting (`orchestration/controller.py:571`) | Fix #6; chaos 3 |
| 9 | prompt-context-engineering-1 | high | a1 | Caps of 1,536–4,096 tokens must hold reasoning; no effort is sent; identical retries (`providers/base.py:15`). The effort, cap and ladder are adapter behaviour that ports into the gateway | Fix #7; Tier-0 C3 |
| 10 | prompt-context-engineering-12 | high | a1 | Safety and context-overflow stops are retried as "truncated"; 408 is never retried (`providers/http.py:255`). The mapping ports as is | Fix #8; cassettes |
| 11 | orchestration-control-2 | high | a1 | The cutoff counts the run's own siblings as capacity delay and skips already-sent paid proposals (`controller.py:504`). "Never skip a sent step" lives in the kept part of `advance_run` | Fix #13 |
| 12 | budget-admission-1 | high | a1 | Unknown exposure counts in every period (`orchestration/budget.py:111`), locking caps after about 14 cached meetings. Ledger v2 keeps the same rule | Fix #15; 30-day liveness |
| 13 | exports-read-adapters-3 | high | a1 | Historical reads re-run today's reducers (`reports/read_adapters.py:225`), so any decision-rule change makes saved reports unreadable. A prerequisite for the redesign | Fix #17; chaos 10 |
| 14 | persistence-schema-2 | high | a1 | Unpruned growth pushes the backup past 512 MiB, which locks writes, and recovery needs a successful backup (`operations/recovery.py:270`) | Fix #19; chaos 4 |
| 15 | security-3 | high | a1 | Receipts and report versions grow quadratically (`api/assessments.py:131`). Storing references plus retention survives every design; the multi-tenant attack is hosted-only | Fix #19, with persistence-schema-2 |
| 16 | calculation-readiness-4 | high | a1 | A provable hard-cost failure is reported as "unknown" (`orchestration/reporting.py:69`). The lower bound is deterministic core used by `decide()` rule 1a and by the bench keys | Next in line (Phase 1) |
| 17 | prior-audit-recheck-a-1 | high | a1 | "Ready" never expires and the deadline is never checked (`reporting.py:146`). Freshness is a readiness rule that survives | Next in line (Phase 1) |
| 18 | real-llm-robustness-1 | **critical** | a2 | The 8,000-byte footprint rejects natural outputs: 0% completed and 3% recommendation in the harness (`providers/base.py:18`) | Fix #9 (flag); deleted for good by token budgets (A1.3) |
| 19 | real-llm-robustness-4 | high | a2 | A stray `questions` field is fatal outside intake (`providers/base.py:227`) | Fix #10 (flag); per-stage schemas (Phase 1) |
| 20 | real-llm-robustness-5 | high | a2 | Moderator roles retry the same provider only (`orchestration/policies.py:110`) | Fix #11 (flag); the Council has no moderators (§4.6) |
| 21 | cost-latency-economics-1 | high | a2 | The $0.40 finishing reserve refuses the audit after four paid calls (`orchestration/budget.py:302`) | Fix #12 (flag); the MeetingPlanner hold (A2.5) |
| 22 | vision-gap-1 | **critical** | b | Production has no debate (`orchestration/controller.py:568`, `unsupported_stage`) | A2.1–A2.2 (the exchange); A1.1 |
| 23 | deliberation-science-1 | high | b | The answer is the synthesizer's pick (`reporting.py:222`); positions are never tallied | `decide()` (A1.1); Probe 02 S1 and Probe 7 replays (A1.2) |
| 24 | deliberation-science-2 | high | b | An unreferenced audit defect forces a correction that can flip a unanimous panel (`protocol.py:101`) | A1.1 "unsupported never flips"; no correction loop |
| 25 | deliberation-science-3 | high | b | No perspectives; the role is the vendor name (`controller.py:260`) | Lens-card packet test (A1.6); the Latin-square record |
| 26 | deliberation-science-4 | high | b | An OpenAI chair is hard-wired over vendor-labelled peers (`controller.py:264`; `worker/tasks.py:54`) | No chair seat; letters, shuffling and the scrub canary (A1.6) |
| 27 | deliberation-science-5 | high | b | Known-unknowns force paid corrections with no new information (`protocol.py:97`) | A1.1 "known-unknown → condition" |
| 28 | claims-discussion-3 | high | b | An answer from a superseded synthesis closes an objection (`research/discussion.py:266`) | Version-bound objection events (A2.2) |
| 29 | claims-discussion-5 | high | b | Severity depends on which JSON field the model used (`discussion.py:29`) | One structured objection type with explicit severity |
| 30 | tests-slice-2-4 | high | b | An objection is "resolved" by any in-scope reference plus "ok" (`backend/tests/test_discussion_integrity.py:229`) | The objection lifecycle (§2.7) |
| 31 | orchestration-control-3 | high | b | An unaudited corrected synthesis inherits the audit verdict (`reporting.py:137`) | No correction loop; Phase-0 reports labelled experimental |
| 32 | prompt-context-engineering-5 | high | b | ID-only citations let a fabricated "pass" become the verdict (`research/claims.py:30`) | Verified quotes in Phase 1 (A1.2) |
| 33 | calculation-readiness-2 | high | b | One unaudited model verdict publishes `no_feasible_option` (`reports/readiness.py:9`) | `decide()` rule 4 (rule-1-grade eliminations only) |
| 34 | calculation-readiness-3 | high | b | An owner "fail" is neutralized by a model "pass" (`reporting.py:193`) | A1.1 "an owner fail always eliminates" |
| 35 | decision-report-builders-1 | high | b | A recommended option with an incomplete quote vanishes from the tradeoff text (`reports/tradeoffs.py:160`) | The memo built from the decision; rule R5 test in Compare-offers (Phase 3) |
| 36 | decision-report-builders-2 | high | b | "What would change" cannot change non-cost choices (`tradeoffs.py:192`) | What-if recomputation over cruxes (§2.8 step 8) |
| 37 | e2e-dynamic-run-2 | high | b | A $0 status quo wins by rule (`reports/insights.py:5`) | The status quo as a baseline; bench archetype 4; rule R7 |
| 38 | docs-product-plans-2 | high | b | The meeting is invisible (`frontend/app/live-workspace.tsx:687`) | The SSE room (A1.5) |
| 39 | docs-product-plans-3 | high | b | Only 2–4 priced options (`reporting.py:53`) | The Frame and decision kinds (A1.4) |
| 40 | exports-read-adapters-2 | high | b | Exports are not self-contained (`reports/exports.py:338`) | Memo-first exports (A3.2) |
| 41 | prior-audit-recheck-a-2 | high | b | 48 KB, 24-passage and 2,000-character caps block ordinary documents (`controller.py:151`); the Phase-0 flag raises the ceilings | CapacityModel; "preflight ⇔ adapter" property |
| 42 | prior-audit-recheck-a-4 | high | b | Consent omits attachments, private fields and search recipients (`live-workspace.tsx:675`) | "Ready to convene" lists every recipient, file and field (Phase 2) |
| 43 | experiments-debate-runner-3 | high | b | A $2 per-trial cap defunds the study's debate (`experiments/study_runner.py:174`) | The study runner is retired; arms run on the product engine with the planner hold |
| 44 | experiments-debate-runner-4 | high | b | The study publishes the raw synthesis and skips the report guards (`study_runner.py:655`) | Evaluation scores the product's DecisionRecord (A4.1) |
| 45 | visual-core-4 | high | c (visual) | The visual subsystem is 24% of the backend and not isolated (`visual/jobs.py:48`). Its two coupling defects are class (a): budget-admission-2 and visual-image-worker-9 | Deletion (D2), or re-enable gates |
| 46 | visual-image-worker-2 | high | c (visual) | Every image call is booked as permanent "unknown" (`providers/images.py:282`) | Deletion; if kept, use fix #15's pricing rule |
| 47 | research-retrieval-1 | high | c (research) | HTML extraction glues table cells and corrupts prices (`research/fetcher.py:233`). Uploads are text-only and never use this extractor | Gate before research returns; reuse the fix for any future HTML or PDF upload extractor |
| 48 | tests-slice-5-3 | high | c (research) | Every web search is booked as permanent "unknown" (`research/service.py:262`) | Disappears while research is off; otherwise fold into fix #15 |
| 49 | app-config-security-1 | high | c (hosted) | Anonymous login requests lock out every invited user (`security/hosted.py:158`) | A gate before any hosted pilot |

**Totals.** (a1) 17, three of them process; (a2) 4; (b) 23; (c) 5. That is 49.

### 7.4 The first 25 fixes, in order

Ordered for value: first the yardstick, then the wedges a single local owner can hit, then what real meetings need, then the prerequisites for changing the protocol, then the rest of containment and control. A "+" bundles a second id only where it is the same code change.

| # | Finding(s) | One-line reason |
|---|---|---|
| 1 | audit-history-trajectory-4 | Build the 369-entry register and port the probes as strict behavior tests so a fix can be verified by an executable check |
| 2 | tooling-ci-contracts-1 + real-llm-robustness-2 | Port the realistic fake-model harness into CI as Tier 0 and record today's 3% baseline, so every later fix is judged on meeting outcomes |
| 3 | complexity-metrics-1 (+ claims-discussion-6 trigger) | Per-run exception isolation; commit the receipt before advancing; a `RoundRobinError` base class. One report error currently stops dispatch, and `scripts/dev.py:100` then stops the stack |
| 4 | concurrency-durability-1 | Settle the step in every fenced branch; a wedged run holds the deployment's only admission slot forever |
| 5 | budget-admission-2 | Remove visual operations from text admission (`admission.py:63-112,203`) and give tombstones a finite expiry; today one deleted design permanently fails every text meeting |
| 6 | docs-eng-failure-ops-2 | Limit the durability gate to durability errnos and pause instead of failing; macOS's low default file limit makes EMFILE realistic |
| 7 | prompt-context-engineering-1 | Per-stage effort on all three vendors; caps that fit reasoning plus answer; a truncation ladder; Celery soft and hard limits and the Redis visibility timeout moved together (`worker/app.py:10-12`) |
| 8 | prompt-context-engineering-12 | Correct the stop-reason map: safety and overflow stops currently burn paid retries |
| 9 | real-llm-robustness-1 (flag) | Footprint off and packet ceilings raised; natural outputs currently complete 0% of meetings |
| 10 | real-llm-robustness-4 (flag) | Strip stray `questions`/`proposed_changes` into next-evidence items; one clarifying question currently discards a paid synthesis |
| 11 | real-llm-robustness-5 (flag) | Send a retryable final-role failure to a different healthy vendor (auditor ≠ synthesizer) |
| 12 | cost-latency-economics-1 (flag) | Size the finishing reserve from worst-case bounds, or refuse Start with $0 spent |
| 13 | orchestration-control-2 | Never skip a sent step, and stop counting the run's own siblings as delay; with real latencies the cutoff currently discards paid proposals |
| 14 | worker-dispatch-5 | Authorize a call only if its deadline covers the stage's p50 × 1.2; never send with a 0.5–1 s deadline |
| 15 | budget-admission-1 | The minimal ledger patch: period attribution with a $5 open-liability cap, cached tokens at the input rate, well-formed error responses not billed, searches at their fixed price |
| 16 | prior-audit-recheck-b-3 | Record the provider-reported model, reasoning tokens and request id; calibration and evaluation need to know what actually ran |
| ▶ | **Milestone M1** | Calibration (≤ $10) and the ten real meetings can run: Phase 0b, A0b.1–A0b.7 |
| 17 | exports-read-adapters-3 + persistence-schema-5 | Store a content hash at publication; reads render and verify the stored report; golden historical reports in CI. Needed before any decision rule changes |
| 18 | orchestration-control-8 | A policy registry, so each run executes the version it pinned; needed before the Council deploys next to in-flight and awaiting-input meetings |
| ▶ | **Milestone M2** | Safe to change the protocol: Phase 1 may start |
| 19 | persistence-schema-2 + security-3 | An oversized backup raises an alert instead of a write lock; retention for receipts, outbox and attempt payloads; receipts store references |
| 20 | worker-dispatch-1 | Unlimited broker reconnects, and `dev.py` restarts crashed children; a 12-second Redis blip currently ends the worker |
| 21 | worker-dispatch-2 | Release held reserves at the terminal state; stranded holds silently shrink the daily budget |
| 22 | worker-dispatch-3 | A cap denial on one proposal no longer throws away its two paid siblings |
| 23 | api-meetings-events-8 | Accept Stop at any non-terminal version; the owner's only control currently fails with 409 while spending continues |
| 24 | security-5 | Send anti-framing headers (`frame-ancestors 'none'`, `X-Frame-Options: DENY`) from whatever serves the static export; Next.js `headers()` does not apply with `output: 'export'` (`frontend/next.config.ts:5`) |
| 25 | visual-image-worker-9 + visual-renderers-native-3 | Remove the image import from the dispatcher loop and hard-disable the no-sandbox native renderer; both are mandatory parts of the quarantine whatever D2 decides |

Lanes A (items 3–6) and B (items 7–16) touch different code and can run in parallel if two agents work at once. Item 3 must land before the first real meeting.

### 7.5 Next in line

These are scheduled into Phases 1–3:
- **Phase 1:** app-config-security-7 (execution mode becomes a real gate); calculation-readiness-4, -7, -8 and prior-audit-recheck-a-1 + -7 (the deterministic core).
- **Phase 2:** budget-admission-5 + -6 + concurrency-durability-8 (concurrency and O(1) authorization, needed before the evaluation campaign); real-llm-robustness-10 (retry hints, quota); orchestration-control-11 (half-open circuit); budget-admission-7 (reconcile tool).
- **Before Phase 3 ends:**
  - concurrency-durability-4 and -6 (outbox amplification; publishes inside lock-holding transactions);
  - real-llm-robustness-11 + app-config-security-2 (plain-language failures; CLI reasons);
  - frontend-client-design-config-3 and -5 (pending receipts; request timeouts in the kept `api-client.ts`);
  - docs-eng-failure-ops-4 and -6 (restore into service; poison tasks);
  - operations-recovery-2, -4 and -5 (atomic manifest, abandoned deletions, blocking in the event loop);
  - persistence-schema-4 (backup lock convoy);
  - prior-audit-recheck-b-7 (`/ready` with heartbeats);
  - exports-read-adapters-4 (DB clock for cutoffs);
  - api-meetings-events-3 (uploads off the event loop);
  - docs-eng-failure-ops-8 (fail closed when hosted settings are present without `ROUND_ROBIN_ENV`, before any non-loopback exposure).

### 7.6 Medium findings by theme (170)

All 170 map to exactly one theme (`synth/themes.py`).

| Theme | n | Class | Notes |
|---|---|---|---|
| T1 Meeting design and decision semantics | 15 | b | claims-discussion-1 (a universally upheld objection closed as resolved), -7, -9; deliberation-science-9 (no uncertainty channel); orchestration-control-7; real-llm-robustness-8; vision-gap-9 (advisers cannot table options); tests-slice-4-6; e2e-dynamic-run-7, -8; complexity-metrics-6, -7; cost-latency-economics-7; sample-fixtures-ui-2; persistence-schema-6. Each becomes a Council acceptance or property test |
| T2 Model contract, prompts and evidence handling | 7 | b | claims-discussion-8, prompt-context-engineering-6, -7, providers-text-7, -8, real-llm-robustness-9, security-1. Closed by per-stage schemas, static handles, conversational repair, trust tiers and per-item Frame acceptance |
| T3 Provider adapters and recovery | 5 | a | real-llm-robustness-10, orchestration-control-11, prior-audit-recheck-b-3, app-config-security-2, real-llm-robustness-11. They port into the gateway unchanged |
| T4 Money, admission and throughput | 9 | 7a / 2b | (a) worker-dispatch-2, -3, -5, budget-admission-5, -6, -7, concurrency-durability-8. (b) budget-admission-4 (becomes the config-v2 validator) and docs-eng-phases-blueprint-5 (becomes plan-and-price) |
| T5 Runtime durability, broker and operations | 15 | a | worker-dispatch-1, concurrency-durability-4, -6, docs-eng-failure-ops-4, -6, operations-recovery-2, -4, -5, persistence-schema-4, prior-audit-recheck-b-7, claims-discussion-6, exports-read-adapters-4, api-meetings-events-3, visual-image-worker-9, app-config-security-7. The concurrency lens found each has a small, local fix. If the Phase-4 ADR moves to a Postgres queue, three of them become moot, but they are cheap now |
| T6 Deterministic core | 10 | 3a / 7b | (a) calculation-readiness-7 (unit ignored: a monthly line counted 12×), -8, prior-audit-recheck-a-7. (b) calculation-readiness-1, decision-report-builders-3, -5, -7, e2e-dynamic-run-9, -10, reuse-lineage-assessments-1, carried as named tests (rules R1–R11) |
| T7 Product surface: UI, exports, onboarding, follow-ups | 31 | 3a / 28b | (a) in kept code: api-meetings-events-8, frontend-client-design-config-3, -5. (b) superseded by the room, Frame, memo, onboarding and re-convene: live-ui-*, exports-read-adapters-1, -5, -6, prior-audit-recheck-a-3, -6, -9, -10, -11, vision-gap-11, reuse-lineage-assessments-3..-7, sample-fixtures-ui-3, -8 and others |
| T8 Security and privacy outside hosted mode | 3 | a | security-5 (clickjacking), docs-eng-failure-ops-8 (implicit development identity), persistence-schema-5 (fixed with fix #17's publication hash) |
| T9 Hosted mode | 3 | c (hosted) | app-config-security-3, -4, -6; gates before a hosted pilot |
| T10 Public web research | 6 | c (research) | research-retrieval-2, -3, -6, -7, -8, security-4; gates before the research desk returns |
| T11 Study runner and evaluation methodology | 20 | b | experiments-debate-runner-*, experiments-evaluation-stats-*, deliberation-science-7, prior-audit-recheck-b-4, -5, -10, audit-history-trajectory-7, complexity-metrics-11. Superseded by DecisionBench on the product engine (§5) |
| T12 Visual, image and native subsystem | 26 | c (visual) | visual-api-views-*, visual-core-3, -5, visual-image-worker-3..-8, visual-renderers-native-*, experiments-runner-visual-eval-1, -2, -4, frontend-client-design-config-6, -7, tooling-ci-contracts-2. visual-renderers-native-3 is hard-disabled now regardless (fix #25). Lessons carried forward: critics should adjudicate, not union, their objections (visual-api-views-9), and a seat's conflicting verdicts resolve conservatively (visual-core-5) |
| T13 Tests, tooling, docs and process | 20 | a (process) | audit-history-trajectory-5, -6, budget-admission-9, complexity-metrics-3, tests-slice-1-1, -1-4, -2-3, -6-4, -6-5, frontend-tests-1, -4, -7, -8, -9, e2e-tests-5, tooling-ci-contracts-7, docs-eng-failure-ops-10, docs-eng-phases-blueprint-9, docs-product-plans-6, real-llm-robustness-2. Closed by the test reset (§3.7), CI budgets and the documentation diet |

The medium totals are (a) 56, (b) 79 and (c) 35.

### 7.7 Low findings (110)

- **The 55 unverified-low findings** are reproduced before any work. Those in deleted or superseded code close with that code.
- **The 55 confirmed lows** are fixed when their module is next touched, or deleted with it. The exceptions already scheduled above are orchestration-control-8 (fix #18), tooling-ci-contracts-6 (`ops check-live`) and docs-eng-failure-ops-7 (fix #7).

---

## 8. Decisions the owner must make

| # | Decision | Options | Recommendation | Why (evidence) | Needed by |
|---|---|---|---|---|---|
| D1 | Who decides the answer | (a) a computed, evidence-gated vote with an LLM clerk; (b) an LLM chair constrained by rules (product-experience); (c) today's synthesizer, audit and correction | **(a)**, with (b) kept as an evaluation arm that can replace it behind the same interface if it wins | One model's free-text output on the decision path is the root of deliberation-science-1, -2, -4 and vision-gap Probe 7. A computed rule is permutation-invariant and property-testable. Two of three judges | Phase 1 |
| D2 | The visual, image and native subsystem | (a) quarantine now, delete from main behind an archive tag; (b) quarantine and freeze as an optional package; (c) keep as is | **(a)** after the owner signs off. Quarantine (fixes #5 and #25) is mandatory either way | 23.6% of the backend and about 550 KB of tests, off by default, still able to break text meetings (visual-core-4, budget-admission-2). The owner authorized it (`docs/VISUAL_DESIGN_WORKFLOW.md:9`), but its own demand gate of three target users with unmet visual jobs (`:15`) was never met (docs-product-plans-5). It can return as a ≤ 30 KB meeting type | Phase 0b |
| D3 | Public web research | keep it off until the R bucket closes, or fix it now | **Keep it off** | Price-corrupting extraction (research-retrieval-1) and the unknown-cost ratchet (tests-slice-5-3). Uploads cover Phase 1–3 needs | Phase 0b |
| D4 | Hosted or multi-user mode | keep it off until the H bucket and throughput are fixed, or pilot now | **Keep it off** until Phase 5 | The anonymous login lockout (app-config-security-1); one running meeting per deployment (`orchestration/admission.py:131-133`) | Phase 0b |
| D5 | Study runner and sample world | retire, or maintain | **Retire both**: port the debate-sequencing ideas, and replace the sample world with recorded real meetings | A second orchestrator and ledger (prior-audit-recheck-b-4); a demo the engine cannot reproduce (sample-fixtures-ui-3) | Phases 2–3 |
| D6 | Runtime | keep Celery/Redis and fix in place, or move to a Postgres-only queue now | **Keep and fix now.** Decide the queue by ADR in Phase 4 | The concurrency lens found local fixes for each defect. A rewrite now delays real meetings by about 5 weeks (judges' correction of simplify-rearchitect) | Phase 4 |
| D7 | Vendors and keys | three vendors mandatory, or single-vendor allowed; keys in environment variables only, or in-app storage; OpenRouter now, later or never | **Single-vendor allowed with disclosure; in-app key storage for local single-user use (0600 file plus OS keychain, environment override, never sent to the browser); OpenRouter later and optional, disclosed as a third party** | One key lowers setup cost (vision-gap-11). Self-MoA shows a strong single-model baseline is credible. Its risk (correlated errors) is disclosed and measured as an evaluation arm | Phase 2 |
| D8 | Default preset and spending | Economy, Balanced or Flagship; caps | **Balanced; a $20 monthly cap; the per-meeting maximum = the computed hold** (≈ $2.04 for Standard) | Fixed caps such as product-experience's $1.50 cannot fund the exchange (judge 1); §4.8 | Phase 2 |
| D9 | Decision kinds at launch | which kinds, when | **choose_one and yes_no in Phase 1, plan_review in Phase 2 behind a flag, open ideation in Phase 5** | "Each and every thing" (docs-product-plans-3); these three kinds map onto the Board directly; ideation needs a shortlist step | Phase 1 |
| D10 | Evaluation budget | frugal or full | **About $85 in Phase 0; about $100–150 for economy screening; about $2–3.5k for the confirmatory study only if screening promotes; about $90–130 a month continuous** (frugal option: about $15 a month) | The only way to know whether the room beats one strong model (§5) | Phases 0 and 4 |
| D11 | Process | continue audits, or adopt the moratorium and register | **Moratorium until the Phase-4 results; one register; the §7.1 fix protocol; `AGENTS.md`; two-week cycles ending with 10 transcripts read** | About 14 cycles in two weeks with no real run (audit-history-trajectory-1); findings lost between cycles (audit-history-trajectory-4) | Phase 0a |
| D12 | Test-suite reset | keep the ~4,800 pins blocking, or quarantine them | **Port the invariant list, move the pins to a non-blocking `legacy_tests/`, and delete each with its module** | 69% of test files are audit pins (audit-history-trajectory-5), yet green suites coexisted with a 3% realistic recommendation rate | Phase 1 |
| D13 | Data retention and privacy | how long to keep raw model outputs; vendor storage | **`store: false`; no background mode; raw outputs kept 30 days, redacted, as an owner setting; models that require vendor retention (such as Fable's 30 days) excluded unless the owner opts in** | Privacy posture (real-model-readiness K12); consent lists every recipient (prior-audit-recheck-a-4) | Phase 0b |

---

## 9. Risks and how each is retired

| # | Risk | Early signal | How it is retired or mitigated |
|---|---|---|---|
| 1 | **The exchange does not beat a vote or self-consistency at matched cost** (a strong prior: Choi et al.; Smit et al.; Ferreira et al.) | Screening Δ in Phase 2 | Vote-first architecture; the computed screening rule (§5.5); the §5.9 table degrades gracefully to the vote; transparency is tested separately by the reliance experiment |
| 2 | **Real models cannot sustain matrix-with-quotes schemas** | Failed-turn and repair rates in Tier 0 and then live | Phase-0 conformance probes; static enums; salvage; a < 2% failed-turn gate on Phases 1–2. Fallback: drop the quote requirement for non-decisive cells |
| 3 | **Verbalized `p_best` is degenerate or overconfident** | Brier score and calibration on the dev split | The status comes from ranks; `p_best` is for display until calibrated; it is always called a "lean" |
| 4 | **Conformity and sycophancy cascades**, toward peers or toward the owner | Harmful-flip rate; uncaused flips; owner-induced flip correctness | Anonymization; changes must cite a cause; the owner's leaning is hidden from openings; planted-fact tests (A2.3); the vote-over-openings fallback |
| 5 | **Correlated errors and shared false evidence** | Fabrication and EVD-07 metrics | Verified quotes; party-bound elimination; one sampled uncontested decisive cell verified per meeting; the owner-attestation gate stays |
| 6 | **Supplier prompt injection** steers every seat at once | Injection success rate (archetype 7, Tier-0 E1) | Trust tiers and spotlighting; the agenda-time pre-scan; the `injection_suspected` defect type; any changed answer blocks the release (A3.1) |
| 7 | **Quote verification is only as good as text extraction** (research-retrieval-1 shows HTML glues table cells) | Verification false-negative rate on table-heavy documents | Text, Markdown and CSV uploads only until a table-preserving extractor passes the price-table fixtures; PDF text arrives in Phase 3 with that test |
| 8 | **Cost and latency creep** | Plan-vs-actual telemetry; TTFAC | Plan-and-price with zero-spend refusal; the agreement gate; caps from p99.5; the Quick preset; caching only when measured; streaming cards; latency priors replaced by Phase-0 calibration |
| 9 | **Migration breaks saved reports or in-flight meetings** | Golden historical-read tests; chaos scenario 10 | Fixes #17–#18 before Phase 1; pinned `ProtocolSpec`s; a frozen legacy reader until export |
| 10 | **Second-system effect**: the new core grows baroque | CI budgets fail; a phase overruns by more than 50% | import-linter and size and complexity budgets; the strangler approach (legacy keeps working); the overrun tripwire |
| 11 | **Hard-won invariants are lost while tests are deleted** | A port-list test missing; a money or fence regression | Port before deleting; `legacy_tests/` stays non-blocking until its module goes; chaos and crash-boundary suites; stop deletions on any invariant regression |
| 12 | **The audit spiral returns** | An audit proposed before Phase-4 data exists | The moratorium; the register as the only backlog; every audit opens with vision conformance and real transcripts (audit-history-trajectory §7) |
| 13 | **The synthetic bench rewards what was built** | Tier 1 and Tier 2 disagree | An independent reference calculator; human-checked keys; archetypes frozen before tuning; Tier 2 and Tier 3 |
| 14 | **Over-reliance**: owners trust a persuasive Board blindly (Bansal et al. 2021) | Reliance experiment; override rates | Minority report and crux before the decision control; agreement and evidence on separate axes; no "% chance" |
| 15 | **Vendor API drift and price changes** (Gemini `CONTINUATION`; Carbon doubles on Dec 1; Flash on Jan 1) | The Tier-1 nightly conformance run | Effective-dated tariffs with expiry alerts; `unmapped_stop` is never retried blindly; quarterly re-verification of the documentation |
| 16 | **Weaker key security** with in-app storage | A key in any browser payload or log | 0600 file plus keychain; environment override; local single-user only; a leaked key is a release blocker |
| 17 | **Evaluation spend overruns** | Eval-owner ledger | A dedicated evaluation owner with caps; vendor-side spend limits; economy screening first; flagship only if promoted |
| 18 | **The owner's time is overloaded** (transcripts, labels) | Missed meeting reviews | 10 transcripts per two-week cycle; about 20 minutes a week of labels; judges take the volume once κ ≥ 0.6 |

---

## Appendix A. Corrections applied from the judges' fact-checks

| # | Source | Error the judges found | How this plan corrects it |
|---|---|---|---|
| 1 | simplify-rearchitect | A cost estimate on a visible-output basis ($0.30–0.45 for flagship Standard) | A reasoning-inclusive cost model (§4.8), to be replaced by Phase-0 calibration |
| 2 | simplify-rearchitect | A default rule ("cheapest arm within 3 points by a one-sided 90% CI") that cannot work at n ≈ 76 | A computed screening rule plus a sized confirmatory test (§5.5) |
| 3 | simplify-rearchitect | "Real models were unusable on v2 anyway", used to block live mode | Real meetings in Phase 0b behind a flag; the counterfactual shows 3% → 94% |
| 4 | simplify-rearchitect | Sized for 2–3 engineers; a near-total rewrite in the first month | Sized for one owner with AI agents; keep the runtime; strangler approach |
| 5 | product-experience | Default caps ($1.50 Standard) cannot fund its own cross-examination | The per-meeting maximum is the computed hold (≈ $2.04 Balanced, ≈ $3.70 Flagship for Standard) |
| 6 | product-experience | An underpowered default-depth gate (40 cases; 6 of 10 preferences, p ≈ 0.38 under the null) | DecisionBench with computed power (§5) |
| 7 | product-experience | Self-MoA described as evidence for diverse prompting | Self-MoA aggregates repeated samples of the single top model. It makes S2 a hard baseline; lenses must earn their place by ablation |
| 8 | product-experience | An overloaded Phase 0 (31 fixes, visual deletion, Settings, OpenRouter, harness, 10 meetings in 1–2 weeks) | Phase 0a (days) and 0b (2–3 weeks); the onboarding UI moves to Phase 2; OpenRouter later |
| 9 | product-experience | Optimistic latency and reasoning assumptions (about 1.5K hidden tokens per call) | About 6K output including reasoning per opening; Standard p50 ≈ 4.4 min, p95 ≈ 7.9 min (Balanced) |
| 10 | product-experience | Assigned advocates counted as votes; an owner-fact test that rewards sycophancy; citations unverified until Phase 3 | Advocates never vote; use-or-dismiss plus planted-fact correctness; quote verification in Phase 1 |
| 11 | product-experience | "21 of 42 rows" attributed to live-ui-4 | It comes from the e2e-dynamic-run lens (`audit/lenses/e2e-dynamic-run.md:40`; the finding is merged as e2e-dynamic-run-11 under exports-read-adapters-5) |
| 12 | deliberation-engine | General questions deferred to Phase 5 (docs-product-plans-3 filed in the wrong phase) | choose_one and yes_no in Phase 1; plan_review in Phase 2 |
| 13 | deliberation-engine | Board compilation and `decide()` inside the barrier-close transaction | The receipt commits first; the decision runs in its own transaction via the outbox (§3.4) |
| 14 | deliberation-engine | Per-request handle enums | Static `$defs` enums per schema version, pending Phase-0 probes |
| 15 | deliberation-engine | A linear pool of uncalibrated probabilities and an ambiguous "majority" | A rank-based status, `p_best` for display only, and a ROC-weighted criteria cross-check (§2.8) |
| 16 | deliberation-engine | Kill criterion A2.4 as a 3-point point estimate; an interim look without a pre-specified adaptive rule | A CI-based screening rule with computed operating characteristics; no interim efficacy look |
| 17 | deliberation-engine | Overclaim ("real models cannot complete the meeting") | "In the realistic fake-model harness; no real model has run" |
| 18 | deliberation-engine | Khan/Michael "consultancy" numbers applied to today's pipeline | Today's pipeline is called *consultancy-shaped*; the correct transfer is the reliance experiment (§5.6) |
| 19 | deliberation-engine | 45 s per reasoning call | About 1–1.5 minutes per reasoning wave in the model |
| 20 | deliberation-engine | Minor: "4 `next_stage` test files"; "9–14 meetings/hour" | 3 files; 8–14 meetings per hour (budget-admission-5) |
| 21 | real-model-readiness | The C3 and D2 rows presented as natural-persona results | Both used the oracle persona; the natural-model baseline is about 0–3% (§6, A0a.2) |
| 22 | real-model-readiness | "54% (36% die at intake)" attributed to prompt-context-engineering-1 | It comes from `audit/lenses/real-llm-robustness.md` §3.1, row C3 |
| 23 | real-model-readiness | OpenAI strict-mode `minLength` rejection presented as settled | Unverified; a Phase-0 probe (§4.4, §4.10) |
| 24 | real-model-readiness | "Calibration and policy, not foundations" understates the scope; Standard kept as today's protocol; Tier 2 omits the self-consistency and vote baselines | The rewritten modules are listed (§3.2); the Council replaces the protocol; S2 and S4 are in every tier |

## Appendix B. Sources

- **Audit evidence:**
  - `audit/collected/verified.json` (all finding ids), `audit/collected/maps.md`;
  - the lens reports `vision-gap.md`, `deliberation-science.md`, `prompt-context-engineering.md`, `real-llm-robustness.md`, `e2e-dynamic-run.md`, `cost-latency-economics.md`, `audit-history-trajectory.md`, `security.md`, `concurrency-durability.md`, `prior-audit-recheck-a.md`, `prior-audit-recheck-b.md`, plus `complexity-metrics` (`share.out`, `probe_model_influence.out`);
  - the four proposals and three judge reports in `audit/plan/`.
- **Research.** Verified by the deliberation-science lens or by the judges against arXiv (2026-11-29):
  - Khan et al. arXiv:2402.06782; Michael et al. arXiv:2311.08702;
  - Choi, Zhu, Li arXiv:2508.17536 and arXiv:2510.07517; Kaesberg et al. arXiv:2502.19130; Ferreira, Liu, Zheng arXiv:2609.35875; Niu & Zhang arXiv:2606.13197;
  - Li et al. (Self-MoA) arXiv:2502.00674; Smit et al. arXiv:2311.17371; Chen et al. (USC) arXiv:2311.17311; Li et al. (sparse topology) arXiv:2406.11776;
  - Wang et al. arXiv:2305.17926; Panickssery et al. arXiv:2404.13076; Tian et al. arXiv:2305.14975; Xiong et al. arXiv:2306.13063;
  - Laban et al. arXiv:2311.08596; Wynn et al. arXiv:2509.05396; Sharma et al. arXiv:2310.13548; Huang et al. arXiv:2310.01798; Kim et al. arXiv:2506.07962;
  - Hines et al. arXiv:2403.14720; Zheng et al. arXiv:2311.10054; ChatEval arXiv:2308.07201; Q. Wang et al. arXiv:2402.18272;
  - Chiang et al., IUI 2024, doi:10.1145/3640543.3645199; Nemeth, Brown & Rogers 2001; Stasser & Titus 1985; Mason 1969; Schweiger et al. 1986; Heuer 1999; Lovallo & Sibony 2010; Spetzler, Winter & Meyer 2016.
- **Added and verified for this plan (2026-11-29):**
  - Bansal et al., "Does the Whole Exceed its Parts?", CHI 2021, [arXiv:2006.14779](https://arxiv.org/abs/2006.14779);
  - Buçinca, Malaya, Gajos, "To Trust or to Think", CSCW 2021, [arXiv:2102.09692](https://arxiv.org/abs/2102.09692);
  - Kahneman, Lovallo, Sibony, "A Structured Approach to Strategic Decisions", [MIT Sloan Management Review 60(3), 2019](https://sloanreview.mit.edu/article/a-structured-approach-to-strategic-decisions/);
  - Barron & Barrett, "Decision Quality Using Ranked Attribute Weights", [Management Science 42(11):1515–1523, 1996](https://pubsonline.informs.org/doi/10.1287/mnsc.42.11.1515).
- **Vendor documentation.** As retrieved 2026-11-29 and cited in real-model-readiness Appendix C: OpenAI reasoning, structured outputs, prompt caching, pricing and error codes; Gemini thinking, structured output, caching and pricing; the Anthropic Messages API (cross-checked by judge 2 against Anthropic's published API reference); the OpenTelemetry GenAI semantic conventions.

## Appendix C. Reproducing the numbers in this plan

All scripts are standard-library Python, run with `python -I`, and are kept in the evidence bundle rather than this repository:

- **`costmodel.py`.** Council cost per path and preset, worst-case holds, critical-path latency and matched S2 sample counts (§4.8, §5.3): `synth/costmodel.py` (evidence bundle).
- **`oc_screen.py`.** Monte Carlo operating characteristics of the screening rule against deliberation-engine's A2.4 (§5.5): `synth/oc_screen.py` (evidence bundle).
- **`mcnemar_size.py`.** Exact one-sided McNemar power for sizing the frozen test split (§5.5): `synth/mcnemar_size.py` (evidence bundle).
- **`themes.py`.** Maps all 170 medium findings to themes and checks coverage (§7.6): `synth/themes.py` (evidence bundle).
