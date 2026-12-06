# Round Robin: deep audit report

**Prepared for:** the owner of Round Robin · **Date:** 29 November 2026
**Code audited:** `github.com/pkr26/round_robin`, branch `main`, commit `4e3416e` (27 Nov). The audited snapshot is byte-for-byte identical to that commit.
**Yardstick:** your vision — *"an office meeting room where we debate each and every thing, think from different perspectives, and finally get to the best answer — replicated using AI models."*

No code was changed by this audit. Fixes follow separately, in the order given in §8.4.

---

## 1. The verdict in one page

**Round Robin today is a very carefully engineered safety net around a meeting that does not happen.**

It is a local web app that compares 2–4 small-business supplier offers. When you start a "meeting", three AI providers (OpenAI, Anthropic, Google) each write a sealed memo from *the same instructions*. One OpenAI call, the synthesizer, picks the answer. A second provider audits that pick, and at most one correction round follows. The three advisers never see each other's memos, and none rebuts or revises; the only exchange is the synthesizer answering objections and the auditor challenging its pick. Nobody plays a distinct perspective; each adviser's "role" is literally its vendor name. You can't watch the meeting, because the screen never shows any adviser's memo or position. The real debate loop (critique → evidence review → revision) exists only in an experiment script that has never run against a real model.

Around that thin core sits a large amount of high-quality machinery:
- a crash-safe job system that never pays for the same AI call twice;
- a spending ledger whose caps held in every randomized test while providers billed within their reserved bounds;
- an exact cost calculator;
- evidence provenance;
- PDF/Markdown exports;
- hosted sign-in, backups and recovery;
- a gated image-review subsystem that is a quarter of the backend.

All of it is guarded by 4,736 passing tests, and none of those tests has advisers disagree on the answer or uses a real AI model.

**Three facts decide what to do next:**

1. **It has never talked to a real AI model or a real user.** About 14 audit-and-fix rounds in two weeks hardened edge cases instead.
2. **As shipped, real AI meetings would almost all fail.**
   - Each adviser's answer must fit in an 8,000-byte envelope that is smaller than what the prompts ask for.
   - The output limits leave no room for modern models' hidden reasoning.
   - The default money reserved for the final review can't pay for a flagship auditor.

   In a realistic simulation, natural-length answers completed **0%** of meetings and produced a recommendation in **3%**. Three small changes in the same simulation raise recommendations to **94%** (and full completion to 64%). The plumbing is fine; the calibration is wrong.
3. **The parts that make it a "meeting room" are the parts that don't exist yet:**
   - real exchange between advisers;
   - distinct perspectives;
   - a fair way to decide that shows dissent;
   - a visible meeting;
   - you in the room;
   - any question, not just priced offers.

   And the safety checks don't protect the answer. On 40 test briefs with known answers, when the deciding model picked wrong, the wrong option was still published **81%** of the time. An auditor's explicit, repeated rejection never stopped one.

**What's genuinely good and worth keeping:**
- the durable job and event engine;
- the spending ledger (400 randomized ledger sequences never exceeded a cap while bills stayed within their reserved bounds);
- the Decimal cost calculator;
- owner isolation (48 of 48 cross-owner access attempts correctly refused);
- strong web-fetch security;
- the rule that no adviser can certify its own objection resolved.

All 27 database and queue integration tests that could run without Docker also pass on real PostgreSQL 17 and Redis 8.

**The plan (§8):** keep the engine, and build the meeting on top of it as a **"Council"**:
- three advisers with different jobs, rotated across vendors;
- independent openings;
- cross-examination only where they disagree;
- an answer *computed* by a transparent, evidence-gated vote that always shows dissent;
- a live meeting room you can watch and interrupt.

First, stop the audit spiral and make real models work (about 3 days, then 2–3 weeks). The MVP lands in about 9–12 weeks, and a proven default in about 14–20 weeks.

---

## 2. How this audit was done

| Step | What happened |
|---|---|
| Environment | All tools ran in an isolated scratch environment on copies of the repository; the project itself was never modified. |
| Baseline | Backend: **4,736 passed, 51 skipped, 0 failed** (4,787 collected). Frontend: TypeScript clean, **309/309** unit tests pass. |
| Reading (48 agents) | 30 agents each read **every line** of their slice of the code (209 source/config files; a mechanical check confirmed 100% coverage). 12 cross-cutting agents covered: vision gap, debate research, prompts and vendor APIs, realistic-AI robustness, live end-to-end meetings, security, concurrency, complexity metrics, cost and latency, the Nov-27 audit re-check, and the audit history. 6 agents reviewed the 541 backend unit-test files (the other 18 are integration, fault and helper modules). |
| Findings | 514 raw findings → **329 distinct** after merging duplicates (185 duplicates in 99 clusters). |
| Verification | Every critical and high finding was re-checked by independent agents: two (one reproducing, one trying to disprove) for criticals, one for highs; mediums were checked in batches. **289 verdicts. 274 findings confirmed, none disproved.** 288 of the 289 verdicts were backed by the checker's own reproduction script. Checkers **lowered the severity of about 4 in 10 findings** (119), so the severities below are conservative. |
| Gap closing (8 agents) | A completeness critic named what was still unexamined. Eight more agents then ran 27 integration tests on real PostgreSQL/Redis, did a real-browser accessibility pass, traced how your answers flow, checked vendor schema acceptance against current docs, researched vendor privacy, measured decision quality on 40 golden briefs, corrected the wording of all 49 top findings, and re-verified flagged low findings. |
| Plan | Four independent architects proposed plans (debate design, product experience, simplification, real-model readiness). Three judges scored and fact-checked them; the plan corrects the 24 errors they found (its Appendix A). A final author merged the winner (debate design, 120 points) with the best of the rest. |

Severities follow one rubric:
- **critical:** defeats the core purpose;
- **high:** a significant flaw likely to hit real use;
- **medium:** a narrower defect;
- **low:** minor.

Finding IDs (e.g. `vision-gap-1`) refer to the audit's findings database, which is kept with the evidence bundle outside this repository (§11). Code locations such as `providers/base.py:18` are relative to `backend/src/round_robin/` unless they start with `frontend/`, `docs/`, `scripts/`, `tests/` or `experiments/`; a bare file name such as `controller.py:264` refers to the full path given earlier for that file. Line numbers refer to commit `4e3416e` and will drift as fixes land.

---

## 3. What was built and how it works

### 3.1 The pieces

| Piece | What it is |
|---|---|
| Web app | Next.js/React static site with three pages: `/` (fictional sample meeting), `/live` (the product), `/design` (gated image-review workspace) |
| API | FastAPI on `127.0.0.1:8000`, about 60 routes, every data route scoped to the owner, every command idempotent |
| Worker | Celery (3 processes) that makes the AI calls: at most 3 in flight deployment-wide, a 90-second limit per call |
| Dispatcher | One loop, about once a second, that turns database "intentions" (outbox rows) into queue messages and recovers stuck work |
| Storage | PostgreSQL 17 (25 tables, 5 migrations) is the single source of truth; Redis 8 only carries job IDs; an artifact folder holds exports |
| Optional | Image worker and a containerized Chromium renderer that runs with Chromium's sandbox off (visual mode), operator CLI (`round_robin.ops`), experiment runners |

```mermaid
flowchart LR
  B["Browser /live"] -->|"commands + polling every 700 ms"| A["API (FastAPI)"]
  A -->|"one transaction: state + event + outbox"| P[("PostgreSQL")]
  P -->|"pending outbox rows"| D["Dispatcher"]
  D -->|"job IDs"| R[("Redis")]
  R --> W["Worker"]
  W -->|"authorize, then call"| AI["OpenAI / Anthropic / Gemini<br/>(or the simulator)"]
  W -->|"results"| P
```

Four design rules hold the system together, and they are sound:
1. The database is the truth; messages are only hints.
2. All spending passes through one lock.
3. Late or duplicate work is fenced off by counters.
4. Every paid call is authorized and recorded *before* it is sent, so nothing is ever blindly re-sent.

### 3.2 The life of a meeting today

1. You fill in a typed brief: 2–4 priced options plus a status quo, budget, deadline, requirements and preferences.
2. **Preflight:** a 10-minute, single-use consent snapshot. **Start** freezes everything.
3. **Intake (OpenAI):** may ask up to three questions, once.
4. **Proposals:** OpenAI, Anthropic and Google each write a sealed memo from byte-identical instructions.
5. **Synthesis (always OpenAI):** reads the three memos and picks an option. *That pick is what gets published.*
6. **Audit (a different provider, Anthropic by default):** passes or flags defects. At most one correction plus re-audit.
7. **Report:** mostly written by deterministic code, namely the cost engine, a readiness rule (`ready_to_choose` / `conditional` / `no_feasible_option` / `insufficient_evidence`) and sentence templates. The advisers mainly decide which template branch fires. Across ten test scenarios, changing only the advisers' answers changed 0 to 12 of the report's 44 fields.
8. Export to JSON, Markdown or PDF, and record your choice or outcome later.

The default **simulated mode** makes no AI calls. Its three "advisers" return the same cheapest-option memo, and its audit always passes.

### 3.3 Health of every subsystem (from the 48 reading agents)

No code subsystem rated better than **fair**. The recurring verdict: *careful plumbing pointed at the wrong target.*

| Rated poor | Why, in one line |
|---|---|
| Spending and admission | Arithmetic and locking are correct, but the defaults make real funded meetings fail and "unknown" costs never expire |
| Claims and objections | Careful bookkeeping around a debate that doesn't happen |
| AI provider layer | Good plumbing around a contract real models can't satisfy (8 KB envelope, tiny caps) |
| Evaluation statistics | The planned 16-task study has about 8–11% power to detect even a 20-point improvement |
| Visual core and image worker | Meticulous locally, but enabling it can break all text meetings |
| Product docs | Accurate as engineering specs, unreliable as a description of your vision or of current status |

Rated **fair**:
- orchestration;
- worker and dispatcher;
- calculator and readiness (the calculator itself is among the best code in the repo);
- report builders;
- exports;
- meetings API;
- app configuration and security;
- persistence;
- operations and recovery;
- research and web fetch;
- reuse and lineage;
- live UI, sample UI, client;
- renderers;
- experiments;
- tooling and CI;
- five of the six backend test slices, plus the frontend and browser test suites (the sixth slice rated poor).

Among the cross-cutting reviews:
- the security review rated **good**;
- the realistic-AI review rated **critical**;
- vision fit, complexity and cost rated **poor**.

### 3.4 Size and complexity

- **Backend:** about 980 KB of dense Python in 104 files; one line runs to 3,637 characters. Mean cyclomatic complexity is 10, with 81 functions above 20 (103 across all production code, including experiments and scripts).
- **What the code is spent on:** the code that *defines the meeting* (protocol, prompts, contract, objection ledger, report assembly) is about **9%** of the backend, and the prompts alone are **0.28%**. The gated visual subsystem is **23.6%**.
- **Frontend:** the main `/live` component is a single 82 KB function (in an 87 KB file) with 45 pieces of state.
- **Tests:** about 2.95 MB across 559 files. About **69% of test files are audit-round mutation and regression pins**: they catch code-level regressions but are blind to product-level defects nobody encoded, and some break on behaviour-preserving refactors.
- **Audit evidence** in `docs/` is about **10× the size of the source code**.

---

## 4. How far it is from your vision

| Your vision | Today | Evidence |
|---|---|---|
| Debate *each and every thing* | Only priced comparisons of 2–4 options. "Should our bakery open a second location?" gets supplier-cost questions | `docs-product-plans-3`, `orchestration/reporting.py:53` |
| Advisers debate | Proposers never see each other's work. The only exchange is one bounded loop between the synthesizer and the auditor | `vision-gap-1` (critical), `orchestration/controller.py:567` |
| Different perspectives | Byte-identical instructions; the "role" is the vendor name. The sample page *advertises* roles ("Cost and delivery", "Risks") that production never assigns | `deliberation-science-3`, `controller.py:260`; `sample-fixtures-ui` |
| A chair | Always OpenAI, and no setting can change it. It judges a list headed by its own vendor's proposal | `deliberation-science-4`, `controller.py:264` |
| The best answer | The synthesizer's pick alone. Positions are never tallied. In one full run, two of three advisers *and* the auditor preferred B; the report said "Choose A" and listed no dissent | `deliberation-science-1`, `reporting.py:222` |
| You in the room | You can only edit the brief when intake asks. Free-text answers reach advisers as anonymous text they can't cite, and the report re-asks. An adviser's question to you counts as a failure | gap-round finding; `real-llm-robustness-4` |
| Watch the meeting | The live screen never shows any adviser's memo or position; the transcript endpoint exists but is unused. A finished meeting lands you on an activity log | `docs-product-plans-2`; browser pass |
| Works with real AI | Never called. In the audit's simulation with natural-length outputs, 0% of meetings complete | `real-llm-robustness-1` (critical), `audit-history-trajectory-1` |

---

## 5. The verified findings

**Totals after verification:**

| Severity | Count |
|---|---|
| Critical | 2 verified, plus 1 new (measured) from the gap round |
| High | 47 verified, plus 5 new and 2 re-rated from the gap round |
| Medium | 170 verified, plus 10 new and 2 re-rated from the gap round (`calculation-readiness-1` moved up to high) |
| Low | 55 confirmed, plus 55 not individually checked (the gap round re-checked 8 and raised 3), plus 11 new |

None was disproved in verification; the gap round later refuted the failure scenarios of two unverified lows, which stay low with corrected wording. Severities below are the checkers' corrected ones, with wording corrected by the accuracy pass.

### 5.1 Critical (2)

1. **`real-llm-robustness-1`: real answers don't fit** (`providers/base.py:18`).
   - Each adviser's answer is charged at 3× its raw size, plus 640 bytes per claim, objection or response, against an 8,000-byte cap. That leaves at most about 2,700 raw bytes, which is smaller than the stage instructions demand.
   - Natural, instruction-following outputs fail validation, so meetings fail or silently drop analysis.
   - The simulator never produces a realistically sized answer, so all 4,736 tests miss this.
   - Seven agents found it independently.
2. **`vision-gap-1`: there is no debate in production** (`orchestration/controller.py:567`).
   - The three proposers never see, rebut or revise each other.
   - A run frozen with the debate profile is refused at admission (`discussion_policy_incompatible`), and the controller has no debate stages; the critique → evidence-review → revision loop exists only in `experiments/study_runner.py`.
   - Five agents found it independently.

### 5.2 High: the decision itself can be wrong or unfair (18)

| ID | What's wrong | Where |
|---|---|---|
| deliberation-science-1 | The published answer is the synthesizer's pick alone; no code tallies or shows the advisers' picks, so a split (even a unanimous panel against the pick) can be published as consensus | `orchestration/reporting.py:222` |
| deliberation-science-2 | Any free-text "critical defect" from the auditor, with no reference needed, forces the correction round, which can overturn a unanimous panel, and the flip isn't recorded | `orchestration/protocol.py:101` |
| deliberation-science-3 | No perspectives: identical instructions and packets; viewpoint differences come only from vendor differences | `orchestration/controller.py:260` |
| deliberation-science-4 | The chair (intake and synthesis) is always OpenAI, and it reviews a list headed by its own vendor's proposal | `controller.py:264` |
| deliberation-science-5 | Objections clear only through one narrow audit-stage form that no prompt explains; known unknowns burn a paid correction with no new information | `protocol.py:97` |
| claims-discussion-3 | After a correction, the auditor can close a critical objection using an answer from the *superseded* synthesis | `research/discussion.py:266` |
| claims-discussion-5 | Whether a concern can block depends on which JSON field the model used; every "dissent" is hard-coded minor | `discussion.py:29` |
| tests-slice-2-4 | An objection counts as "resolved" on structure alone ("ok" plus any in-scope ID); the adviser who raised it is never consulted | `discussion.py:210` |
| orchestration-control-3 | If the re-audit fails, the report pairs the new, *unaudited* synthesis with the previous audit's verdict | `reporting.py:136` |
| prompt-context-engineering-5 | A model's requirement "pass" is accepted if its citation ID is in scope; the passage is never checked, so a fabricated pass becomes the verdict | `reporting.py:167` |
| calculation-readiness-2 | One model's unreviewed "fail" verdicts can publish "no feasible option" | `reports/readiness.py:9` |
| calculation-readiness-3 | Your explicit "fail" on a requirement is neutralized by any cited model "pass"; the option stays recommended | `reporting.py:193` |
| calculation-readiness-4 | The budget check runs only on complete totals, so with any blank cost line (the editor seeds five per option) a provably over-budget option shows "unknown" | `reporting.py:69` |
| e2e-dynamic-run-2 | A $0 "keep the current approach" is ranked as an ordinary contender with no check against your goal, and becomes the headline in the default mode | `reports/insights.py:5` |
| decision-report-builders-1 | A recommended option with an incomplete quote vanishes from the tradeoff and next-action text | `reports/tradeoffs.py:160` |
| decision-report-builders-2 | "What would change the answer?" is wrong for choices made on non-cost grounds | `tradeoffs.py:192` |
| prior-audit-recheck-a-1 | "Ready to choose" never expires and the deadline is never checked; the live editor can't date quotes, so the Nov-27 #1 fix rarely engages | `frontend/app/live-workspace.tsx:42` |
| docs-product-plans-3 | Only priced 2–4 option comparisons; question-only meetings stall or fail after the paid intake | `reporting.py:53` |

### 5.3 High: real AI models would fail (7)

| ID | What's wrong | Where |
|---|---|---|
| prompt-context-engineering-1 | 1,536–4,096-token output caps must also hold the hidden reasoning modern models do by default; no effort or thinking control is sent; a truncated answer is retried once on the same provider with the same cap | `providers/base.py:15` |
| prompt-context-engineering-12 | Provider signals are misread: OpenAI successes with cached tokens are booked as "unknown" cost (no cache tariff), which, combined with the never-expiring unknown exposure, eventually locks live budgets | `providers/http.py:299` |
| real-llm-robustness-4 | Outside intake, any stray "questions" or "proposed changes" field is a non-retryable failure that throws away a paid answer, even though the schema requires those fields to be present | `providers/base.py:226` |
| real-llm-robustness-5 | The synthesizer and intake roles fail over to another provider only on permanent errors, so a rate limit, server error or timeout spends the one retry on the same provider and an outage can end the meeting with no recommendation | `orchestration/policies.py:110` |
| cost-latency-economics-1 | The default $0.40 finishing reserve ($0.20 per final role) can't pay for an Opus-class auditor, so funded meetings lose the independent review after paying for everything else | `orchestration/budget.py:302` |
| orchestration-control-2 | With real latencies the proposals cutoff counts the meeting's own sibling calls as delay and skips proposals already sent and paid for | `controller.py:499` |
| prior-audit-recheck-a-2 | Uploads are advertised at 1 MiB, but preflight admits only about 15–23 KB of selected text in total; offer names over 40–79 characters fail; deselected uploads still count against the quota | `controller.py:151` |

### 5.4 High: one event can stop everything, or money gets stuck (14)

| ID | What's wrong | Where |
|---|---|---|
| complexity-metrics-1 | One error while publishing a report crashes the dispatcher (it catches only database errors), stopping every meeting; the dev supervisor then shuts down the whole app | `dispatcher/service.py:263` |
| concurrency-durability-1 | A paid result that arrives during a pause leaves its step stuck "authorized", and that run then holds the deployment's only meeting slot until its owner presses Stop | `worker/tasks.py:342` |
| docs-eng-failure-ops-2 | Any export disk error (even "too many open files"), or a failed backup, trips a deployment-wide durability lock that fails every queued and running meeting instead of pausing it | `orchestration/admission.py:29` |
| budget-admission-1 | "Unknown" spend never expires and counts in every daily and monthly window; about 60 meetings lock the default $10/day caps for everyone | `orchestration/budget.py:107` |
| budget-admission-2 | With paid visual access enabled, deleting a meeting through the API while one of its image calls is in flight permanently makes every text meeting skip its proposals and fail; turning visual off doesn't help | `orchestration/admission.py:108` |
| visual-core-4 | The off-by-default visual subsystem (23.6% of the backend) is coupled into core admission | `admission.py:103` |
| visual-image-worker-2 | Every image or vision call is booked as permanent "unknown" cost | `providers/images.py:282` |
| tests-slice-5-3 | Every public web search is booked as permanent "unknown" cost (research mode) | `research/service.py:262` |
| research-retrieval-1 | Web-page extraction glues table cells together, corrupting prices that every adviser then shares (research mode) | `research/fetcher.py:233` |
| persistence-schema-2 | Nothing is ever pruned; at about 1,700 comparisons the backup exceeds its 512 MiB cap, and the failed backup then locks all writes | `operations/recovery.py:270` |
| security-3 | In hosted mode, one invited user can grow records quadratically past the backup cap in about 15 seconds, locking writes for every user | `api/assessments.py:131` |
| app-config-security-1 | In hosted mode, anonymous sign-in requests (about 1,000 per 10 minutes) lock every invited user out of signing in, if timed to the quota's expiry | `security/hosted.py:158` |
| exports-read-adapters-3 | Opening a saved report re-runs *today's* decision rules over it, so any rule change can make old reports unreadable; this must be fixed before the redesign | `reports/read_adapters.py:225` |
| prior-audit-recheck-a-4 | The consent screen omits attachments, private fields and the web-search recipient, and calls text "private" even when it will be shared | `live-workspace.tsx:675` |

### 5.5 High: the product surface (2)

| ID | What's wrong | Where |
|---|---|---|
| docs-product-plans-2 | The meeting's minutes are invisible: no screen or export shows any proposal's position or rationale, so a split panel is published as a single pick | `live-workspace.tsx:687` |
| exports-read-adapters-2 | Exports aren't self-contained: no format states the question, goal, facts or any adviser's position | `reports/exports.py:338` |

### 5.6 High: process, testing and evaluation (6)

| ID | What's wrong | Where |
|---|---|---|
| audit-history-trajectory-1 | About 14 audit/fix rounds in two weeks (tests grew from 133 to 4,736) hardened infrastructure, while the core claim, that three-provider review beats one model, was never measured | `providers/simulated.py:61` |
| audit-history-trajectory-4 | There is no register of findings, and each audit starts fresh; 10 of 12 Nov-17 findings still reproduce untracked | `docs/APPLICATION_REMEDIATION.md:3` |
| docs-product-plans-5 | The "build later phases" override let the visual system be built with no demand evidence, while the debate (your vision) stayed gated | `docs/PROJECT_PLAN.md:41` |
| tooling-ci-contracts-1 | Nothing in CI measures answer quality; the prompts could be inverted (pick the first option, always pass the audit) with all 1,492 related tests still green | `scripts/scenario_summary.py:34` |
| experiments-debate-runner-3 | The study's $2 per-trial cap starves the debate arm at realistic prices | `experiments/study_runner.py:174` |
| experiments-debate-runner-4 | The study grades the raw synthesis, not the report the product ships | `study_runner.py:655` |

### 5.7 New from the gap-closing round

- **Critical (measured): a wrong pick sails through.** Once the synthesizer errs, the wrong option is published 81% of the time. With an approving auditor it is certified "ready to choose" 51% of the time. A *distinct* auditor's explicit, repeated rejection never withheld it: the wrong option stayed the headline, merely labelled "conditional". Only three things stop a wrong pick:
  - a failed budget;
  - your own "fail" with no contrary model verdict;
  - a blanket expired-quote veto (which also blocks right answers).

  The cause: the chair's pick is final (`reporting.py:222`), and an audit rejection only becomes a condition (`reporting.py:140`, `readiness.py:15-18`).
- **High: the tradeoff names the wrong rival.** Whenever a status quo is present (always, in `/live`), the "decisive tradeoff" compares the pick with the status quo, so the real rival is never named. A cost-dominated pick can be certified "Ready" while the narrative hides it.
- **High: your "pass" also loses to the models.** An option you verified becomes "unresolved", the dearer rival is certified "ready to choose", and the next action re-asks you.
- **Re-rated to high: `calculation-readiness-1`.** A live pick that is beaten on cost by another option is certified "ready to choose" in most categories, and the "the prose discloses it" mitigation fails.
- **High: your answers vanish into the brief.** When intake asks its questions, you can only replace the whole brief. There is no question/answer record. Free-text answers reach advisers only as anonymous, uncitable text, and the report then asks you again for facts you already gave. Related mediums: the answer editor hides the questions, "unknown" answers aren't explicit, and the 24-hour window expires silently.
- **High (based on documentation, not yet tested live): Gemini will likely reject the app's response format.**
  - Its 18 `maxItems` limits are sent unchanged, so every live meeting would quietly lose the Gemini adviser.
  - Anthropic will likely accept the request.
  - OpenAI acceptance rests on undocumented validator behaviour that has changed within the past year.
  - Settling it costs a few cents with real API keys; cost-capped probe scripts exist (§10).
- **High: nothing ensures your vendor accounts are on no-training terms.** A free-tier Gemini key, or an OpenAI organization opted into data sharing, would send confidential briefs and supplier documents to a training-eligible tier. Related mediums:
  - Consent doesn't mention retention (OpenAI 30 days, Anthropic 30 days or up to 2 years if flagged, Google 55 days).
  - Gemini requests omit `store:false`.
  - Supplier documents with third-party contact details go to all three vendors verbatim.
- **Re-rated:**
  - `tests-slice-5-11` rises to **high** in hosted mode: "abandoned" records alone can push the backup past its cap.
  - `deliberation-science-11` rises to **medium**: follow-up meetings inject the parent meeting's "recommend A" claims, unattributed, into all three "independent" proposals.
  - `worker-dispatch-7` rises to **medium**: a worker killed after authorization fails the meeting with no retry.

### 5.8 How often does it give a wrong or misleading answer? (40 golden briefs)

40 briefs with a known correct answer were run through the real report code. They covered a $0 status quo, an over-budget cost leader, your "fail" against a model's "pass", ties, expired quotes, a missing decisive charge, crossovers and general questions.

The runs went through the real controller, worker and report code: 156 runs and 272 judged reports, with no crashes. Live reports were re-read after an owner recorded 314 attestations through the real API.

| Mode | Wrong option published | Readiness wrong | Misleading wording |
|---|---|---|---|
| Default (simulated) | 5% (2 of 40), and **no answer at all in 48%** of briefs (19 of 40) despite a clear answer | 55% (22 of 40; mostly under-confident) | 28%, or 45% counting off-plan guidance |
| Live, synthesizer picks correctly | 0%: the code never turned a right pick wrong | 15% | 30%, or 48% counting off-plan guidance |
| Live, synthesizer picks wrong | **81%** (30 of 37); **51% certified "ready to choose"** with an approving auditor | n/a | 37%, or 50% counting off-plan guidance |

- **The audit doesn't protect you.** A distinct auditor's repeated, explicit rejection never withheld a wrong pick; it only added a "conditional" label.
- **Wrong answers track model accuracy, whatever the auditor does.** As a projection from these rates: if the deciding model is right 90%, 80% or 70% of the time, then 8%, 16% or 24% of live reports recommend the wrong option.
- **Correct answers still often read misleadingly.** Common faults:
  - the real alternative is never named;
  - the next action asks for costs of an option already ruled out;
  - "what would change the answer" points at an off-plan budget month;
  - supplier framing is applied to a general question.

### 5.9 Medium and low findings

The 170 medium findings fall into 13 themes. The biggest are:
- product surface (31);
- the visual subsystem (26);
- evaluation methodology (20);
- tests and process (20);
- meeting design (15);
- runtime durability (15);
- the deterministic core (10);
- money and throughput (9).

Highlights:
- **Every live time is in Arizona time.** The live editor saves every brief in America/Phoenix, so dates are judged on Arizona's calendar and most times are shown in Arizona time, unlabelled.
- **The screen and the run can drift apart.** The editor can show one brief while preflight acts on another.
- **Load grows with history.** The history list re-checks every listed run's full report on each load (about 200 queries for 20 meetings) and pages in random order, and waiting tabs re-poll the full state every 700 ms.
- **Errors hide.** A contract error shows as "Connection interrupted" and retries forever.
- **A short Redis blip kills the worker.** About 13 seconds of Redis outage permanently stops it; this was confirmed on a real Redis 8.
- **Contrast fails accessibility.** It is the one failing axe rule: 537 element instances across 35 scans, 11 colour pairs at 3.16–4.47:1.

Every medium and low finding, with evidence, is in the themed reports of the evidence bundle, which is kept outside this repository (§11).

### 5.10 Status of the 27 November audit's 24 findings

| Nov-27 items | Status today |
|---|---|
| #1–#3 (accepted) | **Correct but incomplete.** #1's expiry protection can't be triggered from the live editor, and a side effect discards recommendations on already-excluded options |
| #4 (in progress) | Deterministic now, with residual off-target guidance |
| #5–#12 | **All still reproducible**, several with the identical numbers |
| #13–#24 | **None fixed.** #20 only partially, through a divergent re-implementation. Two are worse than reported: the backup lock has no supported recovery, and the verification drift has widened |

---

## 6. What the tests do and don't prove

- **Unit tests:** all 4,736 backend tests and all 309 frontend tests pass.
- **Real services:** 27 of the 39 service tests that had been skipped (PostgreSQL concurrency races, migration round trip, full backup/restore, real worker processes) ran on real PostgreSQL 17 and Redis 8 and **all passed**. The remaining 12 need Docker.
- **Browser:**
  - The full journey works **by keyboard** (52 Tab stops to Start, visible focus, correct dialog focus return).
  - Nothing scrolls sideways at 320 px.
  - The axe accessibility checker finds no label or ARIA errors; contrast is the only failure.
- **What the tests don't prove:**
  - None of the 4,736 tests has advisers disagree on the option or sends a realistic-size AI answer through a meeting.
  - About 69% of test files pin audit-round behaviour, and at least three pin *incorrect* budget and time behaviour.
  - No browser test checks the answer; the standard journey publishes "Keep the current approach" against the brief's own goal.
- **CI fails on every run.** The "services" CI job fails because a stale browser test fixture violates the current contract (`tests/e2e/deep_visual.spec.ts:19`).

---

## 7. Security and privacy in brief

**Strong:**
- owner isolation (verified on every route);
- CSRF and cookies;
- defences against fetching internal addresses (SSRF);
- path safety;
- no secret leaks found.

**The real risks:**
1. **Untrusted content steers decisions.** Supplier documents are pasted into every prompt with only one sentence of defence. Intake suggestions can be adopted whole in two clicks, with no report or export showing that a model proposed them, and agreeing "fail" verdicts can rest only on a rival's own document.
2. **Hosted mode isn't deployable yet:**
   - the anonymous sign-in lockout;
   - one tenant can trip the write lock for everyone;
   - one meeting at a time per deployment.
3. **Vendor data terms are neither checked nor disclosed** (see §5.7).

---

## 8. How to improve it

The full plan is `IMPROVEMENT_PLAN.md` (150 KB). It was built from the winning proposal (debate design) with the best ideas grafted in from the product, simplification and real-model proposals, and every factual error the judges caught was corrected.

### 8.1 The target: the Council

- **Any question.** Choose one, yes/no, or review a plan. You confirm a one-screen "Frame" of the question, options, criteria and facts. No prices are required.
- **Three advisers with different jobs.** Functional lenses, rotated across vendors so no vendor always plays the same part. They write sealed openings that quote your documents verbatim, and the server checks every quote.
- **A Board, compiled by code.** It shows positions, criteria, evidence, objections and the cruxes where they disagree.
- **Debate only where they disagree:**
  - one round-robin cross-examination, anonymized to avoid brand bias;
  - rebuttals from the challenged author;
  - a check of contested decisive claims by a vendor that wasn't involved.
- **The answer is computed, not dictated.** A transparent, evidence-gated vote (`board-decision-v2`) always shows the minority view. An AI clerk writes the minutes but can't change the outcome.
- **You chair.** Watch it live, add facts, challenge an adviser or add an option at round boundaries. Leave with a one-page memo, minutes and a decision record with a revisit date.
- **Underneath:**
  - a model gateway sized for reasoning models;
  - a priced meeting plan, so money never runs out mid-meeting (the Balanced preset is about $0.36–0.67 expected per meeting, at most about $2.04);
  - fault containment, so one bad event can't stop everything.
- **Proof.** A preregistered benchmark pits the Council against the two strongest baselines at the same cost: the best single model with self-consistency, and a simple three-vendor vote. If debate doesn't earn its cost, the product degrades gracefully to the vote.

### 8.2 Roadmap (sized for one owner working with AI agents)

| Phase | Time | What you have at the end |
|---|---|---|
| 0a Stop the spiral | about 3 days | One register of all findings, each with an executable test; a meeting-quality check in CI; a pause on new audits |
| 0b Contain and meet real models | 2–3 weeks, ≤ $85 AI spend | Today's engine survives real models behind a flag; no single event stops the system; 10 real meetings read; first real baseline numbers |
| 1 Council-Quick, any question, live room | 3–5 weeks | Any choose-one or yes/no question; three lens advisers citing verified quotes; computed answer with dissent; the meeting visible live |
| 2 Exchange and owner in the room | 3–4 weeks | Debate where advisers disagree; your interventions; priced plans; three-step setup; single-vendor mode |
| 3 Trust and polish | 2–3 weeks | Memo-first exports, injection defences, a recorded demo meeting, weekly real-model quality checks |
| 4 Prove it and simplify | 3–5 weeks, about $2–3.5k study | A preregistered study at matched cost; defaults chosen by data; legacy pipeline deleted |
| 5 Grow | gated | Open ideation, research desk, templates, hosted pilot |

**MVP** at the end of Phase 2: about 9–12 weeks. **Proven default** at the end of Phase 4: about 14–20 weeks.

### 8.3 What happens to the findings

| Class | Critical | High | Medium | Meaning |
|---|---|---|---|---|
| (a) Fix now in the current code | 1 | 20 | 56 | The code survives the redesign, or a flagged interim patch is needed so real meetings can start |
| (b) Superseded by the redesign | 1 | 22 | 79 | Don't patch; each closes when a named test passes on the new path |
| (c) Disappears with a quarantine | 0 | 5 | 35 | Visual, web research and hosted mode, if you decide to switch them off (D2–D4) |

### 8.4 The first 25 fixes, in order (for the deferred fix cycle)

| # | Fix (finding) | Why first |
|---|---|---|
| 1 | One findings register with every probe as a test (audit-history-trajectory-4) | Gives "fixed" an executable definition |
| 2 | Realistic fake-model harness in CI as "Tier 0" (tooling-ci-contracts-1) | Judges every later fix on meeting outcomes; records today's 3% baseline |
| 3 | Per-run error isolation in the dispatcher (complexity-metrics-1) | One report error currently stops everything |
| 4 | Settle stuck "authorized" steps (concurrency-durability-1) | A wedged run holds the only meeting slot |
| 5 | Remove visual operations from text admission (budget-admission-2) | One deleted design can fail every text meeting |
| 6 | Scope the durability lock to real disk errors, and pause instead of fail (docs-eng-failure-ops-2) | macOS's low file limit makes this realistic |
| 7 | Reasoning effort and caps that fit reasoning plus answer (prompt-context-engineering-1) | Real models need room to think |
| 8 | Correct the vendor stop-reason map (prompt-context-engineering-12) | Safety and overflow stops burn paid retries |
| 9 | Footprint off and packet ceilings raised, behind a flag (real-llm-robustness-1) | Natural outputs currently complete 0% of meetings |
| 10 | Turn stray questions into next-evidence items (real-llm-robustness-4) | One question currently discards a paid synthesis |
| 11 | Final-role failover to a healthy vendor (real-llm-robustness-5) | One outage currently ends the meeting |
| 12 | Size the finishing reserve, or refuse Start before spending (cost-latency-economics-1) | Funded meetings currently lose the audit |
| 13 | Never skip a sent step (orchestration-control-2) | Paid proposals currently get discarded |
| 14 | Only authorize a call that has enough time left (worker-dispatch-5) | Never send with a 0.5–1 s deadline |
| 15 | Minimal ledger patch: period attribution, cache pricing, no billing for errors (budget-admission-1) | Caps currently lock up within weeks |
| 16 | Record the model each vendor actually reports (prior-audit-recheck-b-3) | Needed to know what actually ran |
| ▶ | **Milestone 1** | Calibration (≤ $10) and the first ten real meetings can run |
| 17 | Store a content hash at publication, and read the stored report (exports-read-adapters-3) | Needed before any rule change |
| 18 | Policy registry: each run executes the version it pinned (orchestration-control-8) | Needed before the Council ships |
| ▶ | **Milestone 2** | Safe to change the protocol; Phase 1 may start |
| 19 | Backup size alert, retention, references in receipts (persistence-schema-2, security-3) | Growth currently becomes a write outage |
| 20 | Unlimited broker reconnects (worker-dispatch-1) | A Redis blip of about 12–13 seconds currently ends the worker |
| 21 | Release held reserves when a meeting finishes (worker-dispatch-2) | Stranded holds shrink the daily budget |
| 22 | A cap denial on one proposal no longer discards its two paid siblings (worker-dispatch-3) | Stops wasting paid work |
| 23 | Accept Stop at any version (api-meetings-events-8) | Your only control currently fails while spending continues |
| 24 | Anti-framing headers on the static site (security-5) | Next.js `headers()` doesn't apply to static export |
| 25 | Unhook images from the dispatcher; hard-disable the no-sandbox renderer (visual-image-worker-9, visual-renderers-native-3) | Part of the quarantine, whatever you decide on D2 |

Each fix will go through the protocol in `IMPROVEMENT_PLAN.md` §7.1: fix → independent review → independent testing, all three passing before the next starts.

### 8.5 Decisions only you can make

The three that matter most:

1. **D1: Who decides the answer?**
   - *Recommended:* a computed, evidence-gated vote, with an AI clerk for the minutes.
   - The alternative is a rule-constrained AI chair, kept as an evaluation arm that can replace the vote if it wins.
2. **D2: The visual/image subsystem.**
   - *Recommended:* quarantine it now (required either way), then delete it from `main` behind an archive tag.
   - It is 23.6% of the backend, its own demand gate was never met, and it can break text meetings. It can come back later as a small meeting type.
3. **D10: Evaluation budget.**
   - *Recommended:* about $85 in Phase 0, then $100–150 for screening.
   - About $2–3.5k for the full study, only if screening shows the debate helps.
   - About $90–130 a month for continuous checks (a frugal option is about $15 a month).

The other decisions:

| # | Decision | Recommendation |
|---|---|---|
| D3 | Public web research | Keep it off for now; uploads cover Phases 1–3 |
| D4 | Hosted multi-user mode | Keep it off until Phase 5 |
| D5 | The study runner and the fictional sample | Retire both; replace the sample with recorded real meetings |
| D6 | Runtime | Keep Celery/Redis and fix in place; decide on a Postgres-only queue in Phase 4 |
| D7 | Vendors and keys | Allow single-vendor use (disclosed); local in-app key storage |
| D8 | Default preset and spending | Balanced; $20 monthly cap |
| D9 | Question types | Choose-one and yes/no first; plan review in Phase 2; open ideation later |
| D11 | Process | Pause audits until the Phase-4 results; one register; two-week cycles that each end with 10 real transcripts read |
| D12 | Test suite | Port the invariant tests, move the 383 audit-pin files to a non-blocking `legacy_tests/` folder, and delete each with its module |
| D13 | Privacy | `store:false` everywhere; keep raw outputs 30 days, redacted; consent lists every recipient |

### 8.6 The biggest risks, and how each is handled

- **The debate may not beat a simple vote or one strong model at the same cost.** Research suggests this is a real possibility. *Handled by* a vote-first design, an honest preregistered test, and a graceful fallback to the vote.
- **Real models may struggle with quote-verified answers.** *Handled by* conformance probes, salvage and repair, and a gate that keeps failed turns under 2%.
- **Conformity:** advisers echoing each other, or you. *Handled by* anonymization, changes that must cite a cause, and your own leaning hidden from the opening round.
- **Supplier text steering every adviser at once.** *Handled by* trust tiers, a pre-scan, and a rule that any injected change blocks release.
- **The audit spiral returning.** *Handled by* a moratorium, one register, and every future review starting from vision fit and real transcripts.

---

## 9. What happens next

No fixes were made as part of this audit. The fix cycle follows the order in §8.4. Each issue goes through three steps: fix, independent review, then independent testing. The next issue starts only after all three pass.

Open decisions before or during that work:
- the visual subsystem (D2);
- the evaluation and calibration budget (D10);
- approving the first real-model calibration run.

---

## 10. Limits of this audit

- **No real AI model was called and no real user was observed.** Every real-model conclusion comes from code, current vendor documentation and realistic fake models. Cost-capped scripts, kept with the evidence bundle, settle the open questions:
  - one schema-acceptance request per vendor (a few cents);
  - a calibration run of 2 briefs × 3 vendors × 4 stages, hard-capped at $5.
- **12 Docker-only tests** (native renderer, broker restart) were not run.
- **The browser pass used Chromium only.** No screen reader or non-Chromium browser was tested.
- **47 low-severity findings were never individually verified.** The main verification skipped the 55 findings first rated low; the gap round then checked the 8 most consequential of them and raised 3.
- **A passing audit doesn't certify correctness.** Severities are calibrated judgements: verifiers lowered about 40% of them and disproved none (the gap round later refuted the failure scenarios of two lows).

---

## 11. Where everything is

This folder (`docs/audits/2026-11-29/`) holds:
- `REPORT.md`: this report;
- `IMPROVEMENT_PLAN.md`: the full plan, including the Council design, target architecture, real-model readiness, evaluation strategy, roadmap, the classification of all 49 verified critical and high findings, the fix order, decisions and risks.
- [Audit findings register](REGISTER.md): current remediation tracking and links to the executable checks.

The detailed evidence is kept outside the repository by the owner. It contains:
- the database of 329 findings with verification votes;
- the 48 agents' reports;
- the themed findings reports;
- the gap-round investigations;
- the plan proposals and judges' scorecards;
- the probe scripts.
