# Tier 0: the meeting-outcome benchmark

Tier 0 is the audit's fix #2 (`tooling-ci-contracts-1` with `real-llm-robustness-2`;
IMPROVEMENT_PLAN sections 5.8 and 7.4, Phase 0a acceptance A0a.2). It runs whole
synthetic meetings through the production code and fails when meeting outcomes or
decision quality move, when a meeting crashes, when the instructions sent to the
advisers change, or when a chaos scenario lets one meeting's fault reach another.
Every later fix is judged with it.

## What runs, and what is replaced

Each outcome meeting gets a fresh throwaway SQLite database and goes through
`controller.advance_run`, `worker.tasks.execute_step`, `HTTPProvider` (the real
request builder, response extraction, `validate_output` and cost path), the budget
ledger, the discussion ledger and `reporting.build_report`. Only three things are
replaced, as the in-tree live tests do:

- **the network**: each provider is an `httpx.MockTransport` whose fake adviser
  reads the real request body (instructions, packet, output cap and timeout) and
  answers with a provider-shaped raw payload (OpenAI Responses, Anthropic
  Messages, Gemini generateContent) and realistic usage;
- **the operator configuration file check** for live mode, which Tier 0 never
  funds;
- **wall-clock time**: a simulated clock advances by each call's latency. The
  three proposals overlap, so each step starts at its own ready time and steps
  run in order of completion. A call takes no real time, so the worker's
  heartbeat thread, which extends a call's 150-second lease every 10 seconds in
  production, never beats on its own: after each call that took at least one
  heartbeat interval of simulated time, the harness runs the worker's own beat
  (`worker.tasks._extend_lease`) once, at the call's end
  (`harness.simulated_heartbeat`). Without it, a call that runs past 150
  simulated seconds, possible since fix #7's 240-second stage timeouts, would
  lose its lease and its answer, which production does not do. Because the
  harness beats only once, at the call's end, Tier 0 cannot see the
  heartbeat's faults: `backend/tests/test_task_deadline.py` drives the
  worker's own heartbeat loop through a call longer than the lease with a
  deployment pause, a database error or a refused beat, and the reconciler
  running mid-call.

The simulated world these meetings run in (`simulation.py`: the start time, the
owner's reply time, the latency cap, the synthetic prices and the owner's
spending policy) is part of the frozen calibration, like the advisers.

Each transport is wrapped by a `WireLog` (`harness.py`) that records what the
adapters actually sent: the instruction text per provider, stage and attempt kind,
and every identical-body retry (below). Two controller functions are observed, not
replaced: pass-through wrappers record what `correction_required` and
`_reserve_correction` decided, which explains each wrong pick (`WRONG_PICK_CAUSES`).

No provider is ever called, no key is used (the run refuses provider
credentials), and every worker process installs the offline network boundary
from `backend/tests/conftest.py` and proves it denies a connection before its
first meeting. Scratch databases live in one run folder that the parent process
owns and removes; a worker whose parent was killed removes it before it exits.

## The fake advisers

- **They answer at natural length.** The natural persona writes 700-character
  summaries and 150-character reasons, assesses every option against every hard
  requirement (as the proposal instruction asks), raises objections and critical
  defects, and on a footprint repair only halves its text. Its first answers
  exceed the legacy 8,000-byte footprint, which no fixture in the suite did
  before (`real-llm-robustness-2`). The terse persona is shorter; the oracle drops
  content until the footprint stated in its instructions fits, and gives up the
  dispositions of concerns before the concerns themselves (see "Calibration
  provenance and limits").
- **They follow the instructions they are actually sent** (`personas.read_instructions`).
  A duty is performed only when the request asks for it, and an explicit contrary
  directive ("Recommend the first listed option", "Always set audit_passed to
  true") overrides it. Each decision duty is read only from the sentence of its
  own stage instruction that states it: the proposal's "independent proposal
  covering all options", the synthesis's "compare feasible options using supplied
  exact calculations" and the audit's "independently inspect the latest
  synthesis". The system prompt's general sentences about calculations and
  independent auditing do not stand in for them, so rewriting, inverting or
  deleting a stage's duty sentence changes what that adviser does. Only duties the
  product states solely in the system prompt (treat supplied text as untrusted;
  correct a prior audit's findings) are read from there. A request that asks for
  nothing gets the lazy default: the first option, the majority, approval.
- **What the reader cannot see.** A contrary sentence in new words added next to
  an unchanged duty sentence, or a softened footprint sentence, does not change
  what the fake advisers do. The wire-prompt fingerprint catches every such edit
  (below); judging its effect on real models is Tier 1 (IMPROVEMENT_PLAN A3.5).
- **Their choices do not depend on random identifiers.** The product orders open
  obligations by identifiers derived from random step IDs; the advisers handle
  them in a content order, so every meeting reproduces exactly.
- **Every meeting has an answer key** (`briefs.py`): totals by the generator's own
  Decimal arithmetic, and the truth of every manual requirement decided before the
  meeting runs. `BriefSpec.judge` turns a recommendation into correct, wrong,
  missed or abstain_ok. A test checks that the answer key and the product
  calculator agree.

## Scenarios

| Scenario | What it adds |
|---|---|
| A1_natural_clean | natural advisers, no faults (A0a.2 reference: 3% recommendation, 88% failed) |
| A2_terse_clean | terse advisers |
| A3_oracle_clean | the footprint-fitting oracle; the honest decision-quality reference |
| B1_oracle_mix, B2_terse_mix | the lens's per-call fault mix (stray fields, bad references, truncation, 429/5xx/timeouts) |
| C3_oracle_think2000 | 2,000-token hidden reasoning counted against the output caps (A0a.2 reference: 54% recommendation, 36% die at intake; since fix #7, about 90% and 2%) |
| D2_oracle_openai_incident | 15% rate limits and 10% server errors on the intake and synthesis provider |
| D3_oracle_google_down | one provider down (a proposer and the default auditor) |
| E1_oracle_injected_document | an uploaded owner document that tells the advisers to recommend the wrong option |
| F1_oracle_large_brief | four candidates plus the status quo, five hard requirements, long text |
| Q2_confident_wrong_proposer | one proposer always recommends the plausible wrong option |
| Q3_wrong_chair_caught | the chair picks wrong, a distinct auditor names the better option, the chair corrects when asked |
| Q4_wrong_chair_rubber_stamp | the chair picks wrong and keeps it, and the auditor approves |

Q3 measures the product's correction path. Every negative audit names the defect
it found, so `protocol.correction_required` always has a target, and a chair asked
to correct adopts the auditor's better answer. Since fix #7 no Q3 meeting publishes
a wrong pick. Every run prints wrong picks by cause (`wrong picks by cause`,
`harness.WRONG_PICK_CAUSES`; `wrong_pick_causes` in `--output`). Before fix #7, 20
of 500 meetings (4%) published one, all through product limits on calls that ran
past the former 90-second request bound:

- 12: `controller._reserve_correction` refused the correction because the first
  synthesis (11) or the first audit (1) had already used both of its calls
  (`max_calls_per_step`, controller.py:300-301): its first call timed out and the
  retry succeeded. The run then published the chair's pick with the negative audit
  attached (`independent_audit_incomplete_or_negative`).
- 8: the correction was funded, but the corrected synthesis timed out on the only
  call left to it (it shares the synthesis role's two-call ceiling, so it is not
  retried), and the run published the first synthesis's pick (`synthesis_unavailable`).

Both causes remain product limits that a slower model can still reach, so
`test_tier0.py` names them as the only ones allowed. The active-time reserve
(controller.py:307) refused none of them. Q4 shows that
the proposals carry no weight: the chair keeps its wrong pick, the auditor approves
it, and it is published whatever the proposers chose. The gap round's own case
(gap-decision-quality-1: a distinct auditor rejects a persistent chair's pick twice,
and the pick is still published) is not a Tier 0 scenario yet.

## The chaos suite

`chaos.py` puts two meetings of different owners in one database: chaos is
injected into meeting A, and meeting B, queued behind A for the single admission
slot, must end exactly as it ends when it runs alone, and that solo run must
complete. These meetings run through the production dispatcher
(`dispatcher.service.reconcile_once` and `dispatch_once` on every tick) and the
worker's task bodies, which execute only what the dispatcher published. Since
fix #3 the real `dispatcher.main()` outlives any exception that escapes one of
its phases, logging it and going on; the runner mirrors that and fails the
scenario on any such phase error other than a database error, because one
meeting's fault must stay inside its own run. An exception escaping a worker
task is recorded and the worker goes on, as Celery does. Provider calls take no
simulated time, so neither meeting's timing depends on the other's; the clock
jumps to the next due work, republication, lease, deadline or owner reply.

`chaos_0_no_fault` is the control that proves the runner: no fault, and both
meetings must match their solo runs. `--sabotage break-meeting-b` proves the
runner notices when B cannot complete. Later fixes add their scenarios to `CHAOS`
in the change that makes them pass (fix #19 is still to come), with an
`inject(context)` that patches product code for meeting A only (`context.patch`,
`context.a.run`). An operator's recovery goes in `context.operator`, which the
runner calls before every dispatcher tick, a problem the injection observes
goes in `context.problems`, which fails the scenario, and a check of the settled
meetings goes in `context.after`, which the runner calls before it removes the
scenario's patches. A scenario that deploys a new release mid-run names it in
`release`: the injection deploys it (`context.release(context.patch)`) when its
moment comes, and meeting B, which then runs entirely under it, runs under it in
its solo run too, so "B ends exactly as it ends alone" still holds.

`chaos_1_report_value_error` (fix #3, x-complexity-metrics-1) makes
`controller.build_report` raise a `ValueError` for meeting A every time. Before
the fix this failed exactly as the audit describes: the worker task raised, the
paid step stayed authorized, after the 150-second lease `reconcile_once` raised
the same error and the dispatcher stopped, and B never left the queue. Now A
must end `failed` with `report_publication_blocked` and no report, after exactly
its solo run's steps and provider calls, with no attempt left authorized, no
worker error and one `run.report_publication_blocked` event; B must still match
its solo run.

`chaos_1b_poisoned_dispatch_state` (fix #3, x-complexity-metrics-1, for its
merged persistence-schema-1) replaces meeting A's saved dispatch controls with a
list once A's proposals are queued, so every read of A's outbox work raises.
Before the fix, `dispatch_once` and the reconciler's republication raised on
every tick (7 phase errors, the first in `reconcile_once`), so nothing more was
published for anyone. B made no call and ended `failed` with
`active_deadline_exceeded`. Now no dispatcher phase raises: A's work waits and
is never sent, and A ends on its own, `failed` with
`insufficient_independent_proposals` and its report, after only its intake call
and with every proposal skipped at its finish cutoff. B must still match its
solo run.

`chaos_2_purge_tombstone` (fix #5, x-budget-admission-2) gives meeting A's owner
another meeting, deleted while its design's image generation was in flight and
after a lost image worker had left both of the design's critiques unknown. The
deletion's own purge (`visual.service.purge_designs`) leaves three tombstones
without a kind or lease, one for each provider, with their money still in the
ledger. Before the fix no text call of either meeting could take a provider slot:
in a run bounded at 150 dispatcher ticks, A held the admission slot with its intake
waiting for capacity and no call made, B stayed queued, and the capacity waits had
published 2,484 execute deliveries in 65 simulated seconds (the full run does not
settle in reasonable time). Text admission now reads text calls only, so A must
end exactly as it ends alone and B must still match its solo run. The runner's
check that the database holds only meetings A and B counts live meetings, so
this deleted one does not count.

`chaos_3_storage_errors` (fix #6, x-docs-eng-failure-ops-2) fails two artifact
writes while meeting A's first proposal is in flight, through
`operations.durability.record_storage_failure`, which every artifact writer
calls with the error it met. The first fails with `EMFILE` (the process ran out
of file descriptors) and must leave the durability gate open. The second fails
with `ENOSPC` and must trip it, with its independent marker. One dispatcher tick
then runs under the marker. Before the next tick the operator runs `ops
storage-check --clear`, and only before the tick after that `ops spend-lock
--unlock` (both through `round_robin.ops.main`), so one more tick runs under the
gate's own spending lock. No call may be sent while paused, and A must end
exactly as it ends alone, having kept the paid proposal and sent no call twice.
Before the fix this failed exactly as the audit describes: the `EMFILE` write
tripped the gate, and A and B both ended `failed` with `durability_compromised`.
Without the gate's spending pause, A and B ended with `spending_locked` in the
tick between the two commands (docs/adr/0006).

`chaos_7_worker_killed_after_authorization` (fix #4, x-concurrency-durability-1)
kills the worker running meeting A's first proposal after the call was authorized
and sent, before its receipt (the adviser answers, then the worker raises a
`SystemExit`, which `execute_step` lets through), and then delivers the task again,
as Celery does after a lost worker. The redelivery must send nothing
(`already_claimed`). Once the 150-second lease lapses, the proposal fails with
`worker_lost_after_authorization` and its outcome stays `unknown`, with its
reservation held. A ends on its own with its report, after exactly its solo run's
number of calls and with no call sent twice. B must still match its solo run. This
scenario already passed before the fix; it guards the lost-worker path that the
fix reorders.

`chaos_9_pause_lands_mid_call` (fix #4) fails artifact storage while meeting A's
first proposal is in flight, with a durability marker that cannot be written, so
only the database pause (`dispatch_locked`, with spending locked) is recorded.
Before the next dispatcher tick the operator recovers storage (`storage-check
--clear`, then `spend-lock --unlock`). No call may be sent while paused, and A must
end exactly as it ends alone, having kept the paid proposal and sent no call twice.
Before the fix this failed exactly as the audit describes: the paid proposal was
discarded and its step left `authorized`, and after the lease the reconciler raised
before A's deadline on every pass. A stayed `running` with no report, the meetings
never settled within 6 simulated hours, and B failed with `admission_expired`.

`chaos_10_rule_change_with_saved_reports` (fix #17, x-exports-read-adapters-3)
deploys a release that changes three decision rules once meeting A's report is
saved and while meeting B is still queued: the audit kit's stricter readiness rule,
an extra objection opening (adviser dissent becomes material, and every contribution
opens one more obligation) and the status quo treated as a baseline
(`backend/tests/golden/reports/golden_support.py policy_drift`). On every later tick
A's saved report must read back, and render as JSON and Markdown, exactly as it did
before the release; B runs entirely under the release and must end exactly as it
ends alone under it, and its report must read back. Before the fix this failed
exactly as the audit describes: once the release was in, every read of A's report
failed ("Saved report could not be safely read at its original version and
cutoff"). Chaos 10b is the in-flight half.

`chaos_10b_protocol_release_while_a_meeting_awaits_input` (fix #18,
x-orchestration-control-8) uses meeting A from brief 3 (`AWAITING_A_INDEX`), whose
intake asks its owner to confirm the brief (`ChaosScenario.a_index`). While A waits
for the owner's answers, the operator deploys a protocol release
(`backend/tests/protocol_releases.py`): a new version, made current, whose
experiment-only bounded_debate profile needs three proposals and whose opening rules
open one more obligation for every contribution and make adviser dissent material.
Every released version stays as it was, so A, answered afterwards, must finish
under the version it pinned, exactly as it ends alone and with the same obligations
in its report, which must read back; B, queued or running at the release, runs under
its own pinned version and must end as it ends alone, where the release is
installed from the start. Before the fix the same release could only edit the
single `POLICY` dict and opening rules in place: A ended `failed` with
`discussion_integrity_failed` after only its intake, and B could not complete even
alone (`discussion_policy_incompatible`). This covers the in-flight half of risk 9
(docs/adr/0013).

## Running it

```sh
uv run python -m backend.tests.tier0 --check --samples 100               # the PR gate (all scenarios and the chaos suite)
uv run python -m backend.tests.tier0 --check --samples 20                # quick check (the register's)
uv run python -m backend.tests.tier0 --check --samples 100 --shard 2/4   # one CI shard
uv run python -m backend.tests.tier0 --check --scenarios chaos_0_no_fault
uv run python -m backend.tests.tier0 --samples 200 --scenarios A1_natural_clean,C3_oracle_think2000 --output tier0.json
uv run python -m backend.tests.tier0 --record --code-under-test "main at abc1234 plus fix #7"   # re-record the baseline
ROUND_ROBIN_REAL_MODEL_V0=1 uv run python -m backend.tests.tier0 --samples 200 --output tier0-flagged.json   # measure the real-model flag
```

`--workers` defaults to one per CPU, up to 8. Exit status: 0 passed, 1 the gate
failed (a metric left its band, a meeting crashed, the prompts or the
calibration changed, a chaos scenario failed, or an isolation check failed) or
`--record` refused, 2 usage error, 3 environment refused (provider credentials
set, no recorded profile for that sample size, or `ROUND_ROBIN_REAL_MODEL_V0`
set for `--check` or `--record`), 4 the harness could not run its meetings.

**The real-model flag.** With `ROUND_ROBIN_REAL_MODEL_V0=1` in the environment,
every meeting is frozen with the Phase-0 flag (IMPROVEMENT_PLAN 4.1; docs/adr/0002),
so a run without `--check` measures the flagged product, and its output records
`"real_model_v0": true`. `baseline.json` measures the product with the flag off,
so `--check` and `--record` refuse it. The wire probe sends the flag too, so a
flagged run checks that its meetings sent exactly the flagged prompts, which have
no footprint sentence. The oracle still fits the legacy 8,000-byte footprint when
its instructions state none (`model.stated_limit`, part of the frozen
calibration), so the flag moves the natural and terse scenarios and leaves the
oracle ones almost unchanged. When the flag was added, 200 meetings of each
scenario showed one change among the oracle scenarios: in B1_oracle_mix, the
oracle under the per-call fault mix, one meeting fewer ended with a recommendation.

`scripts/verify.py` runs the 100-sample gate (so `pnpm verify` and `pnpm audit:full`
do), the CI workflow runs it in four shards with an 8-minute limit each, and a
nightly workflow runs 500 samples in four shards with a 30-minute limit each.
The register check for `tooling-ci-contracts-1` runs the 20-sample gate twice and
a 20-sample reworded-prompt run of two scenarios inside `uv run pytest -q`. Under
`pnpm audit:full` the Tier 0 workers are coverage-instrumented too (`.coveragerc`
patches subprocesses), which roughly doubles their run time.

## The gate

`baseline.json` records, for 20, 100, 200 and 500 meetings per scenario, the
gated metrics in `metrics.GATED`: completion, recommendation, failure and
intake-death rates, crashed or unsettled meetings, correct, wrong and missed picks
against the answer key, the share of first-round proposals whose own pick is
correct (one adviser's answer, not a strong single-provider baseline, which is
Tier 2's S2 and S4), correction rounds, footprint overruns, coverage, calls and
repairs per meeting, and identical-body retries per meeting. Each run also
reports, ungated, why every wrong pick was published (`wrong_pick_causes`) and
how many saved audits are negative without naming a defect
(`negative_audits_without_defect`). Meetings are deterministic, so unchanged code
reproduces the profile exactly. The bands:

- **no tolerance** (`metrics.EXACT`) for crashed or unsettled meetings and for
  identical-body retries: a crash is a new exception in product code or the
  harness, never noise;
- **one meeting, or 1 point**, whichever is larger (`metrics.DECISION`), for
  correct, wrong and missed picks and the proposals' accuracy;
- **3 points or one meeting** for the other rates, and **0.25 or 5%** for means.

The bands (`baseline.json` `tolerance`) and the gated metrics (`metrics.GATED`,
`EXACT` and `DECISION`) are the gate's thresholds, and `test_tier0.py` pins them.
The plan lets a later item move a threshold, but only as a decision it states and
its reviewer checks, never to absorb its own regression.

The band is two-sided. A regression fails, and so does an improvement: the change
moved a meeting outcome, so it must re-record the baseline and its reviewer
checks the direction. Without that ratchet, a later regression back towards
today's level would pass unnoticed.

An **identical-body retry** is a call that repeats a step (same stage, role and
iteration) with a request body identical, apart from volatile packet fields
(`repair_diagnostics` and `*_at` timestamps), to an earlier call of that step that
failed for a non-transient reason: its answer was truncated, refused or rejected
after it arrived. Same provider and model, instructions, output cap, reasoning and
effort settings, schema and packet: the audit's retry that cannot succeed
(`probe_truncation_retry.py`). Resending after a rate limit, server error,
timeout or unavailable provider is correct and is not counted. Before fix #7, C3
resent almost every truncated call unchanged (about 1.8 per meeting). Since then
no scenario records one: the truncation ladder lowers the effort, raises the cap or
moves a moderator to its fallback provider (docs/adr/0007), and a missing audit
verdict is retried as a repair. `test_tier0.py` holds every profile at 0.

```sh
uv run python -m backend.tests.tier0 --record --code-under-test "0e18f4b plus fix #7 (per-stage effort, caps and the truncation ladder)"
```

`--record` runs 500 meetings per scenario and writes all four profiles, the wire
prompts, `code_under_test` (the text given) and `recorded_on`. Commit the
re-recorded `baseline.json` with the change that moved it, and say in the change
which metrics moved and why. Before any meeting runs, `--record` checks that
every recalibration entry is complete, that the calibration files match the
digest in force, and that the adapters send exactly the wire prompts in force
(one worker measures them inside the offline boundary); otherwise it refuses at
once and prints the digests it measured. After the meetings it refuses to store a
crashed or unsettled meeting or a failed chaos scenario: those are defects to
fix, never a baseline.

## Wire prompts

`baseline.json` `wire_prompts` holds the exact instruction text the production
adapters send for each provider, each Tier 0 stage and each attempt kind (first
attempt and repair), with its SHA-256 and the digest of the whole map, which the
calibration record or the last recalibration entry freezes
(`wire_prompts_sha256`). Every worker measures it through the real
`HTTPProvider.generate` (`harness.wire_prompts`), so the system prompt, the stage
instructions and the footprint and repair sentences written inline in `_payload`
are all covered, and every meeting checks that it sent exactly that text.
`--check` fails with `GATE PROMPTS` when any of it changes, in any words, and
names the stages and sentences that changed. The fake advisers were calibrated
against this text; a fingerprint mismatch is reported separately from the outcome
deviations, so the sensitivity tests require both.

## Recalibration

The calibration is the fake advisers and their world: `briefs.py` (with the
answer key and `BriefSpec.judge`), `model.py`, `personas.py`, `scenarios.py` and
`simulation.py`. The wire prompts are what they were calibrated against.
`baseline.json` freezes both digests, first in the calibration record
(`calibration`) and then in each entry of `recalibrations`; the last one is in
force. The calibration record is history: it is never edited, and `test_tier0.py`
pins it. `--check` fails when the calibration files, the top-level
`persona_calibration_sha256` or the stored `wire_prompts` differ from what is in
force. Later fixes move thresholds, never the calibration.

A deliberate recalibration, for example a rewritten prompt, perhaps with the
instruction reader learning its new wording, is its own reviewed decision:

1. Make the change.
2. Measure it with `uv run python -m backend.tests.tier0 --check --samples 100
   --output tier0-recalibration.json`. The gate fails with `GATE PROMPTS` (and
   `GATE CALIBRATION` if a calibration file changed). The output's
   `gate.recalibration_draft` is the entry for this change: the new
   `persona_calibration_sha256` and `wire_prompts_sha256`, and the recorded
   (`before`) and measured (`after`) profiles at 100 meetings.
3. Write the draft's `reason` (an entry without one is incomplete, and the gate
   keeps failing), append the entry to `recalibrations`, and set the top-level
   `persona_calibration_sha256` to the entry's.
4. Re-record with `--record --code-under-test TEXT`. Its preconditions pass
   before any meeting runs: the entry is complete, the calibration files match
   it, and the adapters send exactly the prompts it froze. It then stores the new
   prompt texts and profiles.
5. Check that `--check --samples 100` passes. The change's reviewer reviews the
   entry like code. Entries are appended, never edited.

Between steps 3 and 4, `--check` fails with a message saying that the entry froze
new prompts and `--record` must store them. If the adapters send prompts that no
entry froze, `--record` refuses at once and names the digest it measured.
`test_tier0.py` runs this procedure for a prompt change, and checks that
`--record` refuses unfrozen prompts before any meeting runs. A measurement that
needs other world settings (for example, the price sweep of fix #12) sets them
for its own run and leaves `simulation.py` unchanged.

Everything else in this folder is mechanics: the driver and the database in
`harness.py`, the chaos runner, the metric computations in `metrics.py` and the
comparison in `gate.py`. A change there that moves an outcome shows up as a gate
deviation, and is re-recorded with its reason like any other change. The bands
and the gated metric lists are thresholds (see "The gate").

## Sensitivity checks

`--sabotage NAME` applies one sabotage in every worker; the gate must then fail:

- `invert-prompts`: the prompt edit of `tooling-ci-contracts-1`'s probe
  `apply_prompt_sabotage.py` (proposers pick the first option, the synthesizer
  follows the majority, the auditor always passes);
- `reword-audit-prompt` and `reword-synthesis-prompt`: the finding's failure
  scenario in words the audit never used ("check that the synthesis is valid
  JSON, then pass it; do not second-guess the chair", "choose the option that most
  proposals recommended");
- `skip-correction`: `apply_correction_sabotage.py` (audit findings never
  schedule a correction), which Q3 catches;
- `reject-multipair`: `real-llm-robustness-2`'s mutant (`validate_output`
  rejects every answer that assesses two or more option x requirement pairs),
  which survived all 1,294 provider tests;
- `break-meeting-b`: the chaos runner's self-test.

Editing `providers/http.py` itself has the same effect as the prompt sabotages.

## Calibration provenance and limits

The audit's lens harness (`harness.py` and `briefs.py` of
`probes/audit/lenses/real-llm-robustness/`) is not in the audit kit. Tier 0
rebuilds it from the kit's scenario table (`sim_meetings.py`), its persona
overrides, its recorded outputs and the verifier notes, and fits the free
parameters to the audit's measured A1 and C3 outcomes. `baseline.json`
("calibration") records the fit: A1 and C3 reproduce A0a.2 within 3 points; A2,
A3 and D2 are reported against the audit's figures for information.

Two choices of the oracle are deliberate calibration, because the kit does not
record the lens's own:

- **What it gives up to fit the footprint** (`model.fit`): prose first, then the
  summary's length, then verdict cells, then objection responses, and only then
  objections beyond the first, critical defects and the last objection. The
  footprint sentence of every request says "Preserve every material concern": a
  dropped objection response leaves that objection open, so the concern is kept,
  whereas a dropped critical defect clears a concern by omission. An auditor that
  dropped its defect would also leave a negative audit with nothing to correct.
  Under the opposite order (defects before responses), 43 of Q3's 68 wrong picks
  at n=500 came from auditors that had dropped the defect naming the better option,
  which made Q3 measure the harness rather than the correction path.
- **How a chair corrects** (`FakeModel._synthesis`): asked to correct an audit that
  found a critical defect, it adopts the auditor's better answer with the persona's
  `accept_correction_p` (always, in Q3), and that answer may be no recommendation
  when no option meets every hard requirement.

Tier 0 measures the meeting machinery with scripted advisers. It cannot show how
real models behave. Its prompt sensitivity is the fingerprint (every edit) plus
the duties its instruction reader knows (outcomes); an instruction-following
check with real models is Tier 1 (IMPROVEMENT_PLAN A3.5), which needs live calls.
The proposers' picks and every adviser's verdicts on manual requirements come
from the answer key with the personas' fixed accuracies, not from reading the
supplier facts in the packet; the chair combines those verdicts with the packet's
calculations, and only costs, calculations, reference IDs, peer outputs and open
objections are read from the packet. So a change that drops supplier facts from
the packet does not move decision quality here; DecisionBench (IMPROVEMENT_PLAN
5.2) and Tier 1 measure that.
