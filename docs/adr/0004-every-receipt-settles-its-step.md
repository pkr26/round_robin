# ADR 0004: Every receipt settles its step, and a run's deadline comes first

- Status: accepted, 2026-12-14 (work item x-concurrency-durability-1, the audit's fix #4: concurrency-durability-1)
- Scope: the receipt transaction (T2) of `worker/tasks.py execute_step`; `orchestration/admission.py check_eligible`; and the lease expiry and deadline of `dispatcher/service.py _reconcile_run` (IMPROVEMENT_PLAN 3.4: "step settled in EVERY branch")

## Context

When a paid call's receipt found its verified result ineligible, it completed and reconciled the attempt, discarded the content and returned `late_result_fenced`, but left the step `authorized` with its lease. A denial that lasted until the next dispatcher pass then finalized the run. Two kinds did not:

- `dispatch_paused`, which `advance_run` ignores by design. Its realistic source is `mark_failure()` after a storage error, when the durability marker itself cannot be written, so only the database dispatch lock is recorded.
- A transient denial that only the worker sees, such as an `OSError` in the fail-closed marker scan.

Once the lease lapsed, `_expire_step` found an authorized step with no open attempt and raised `attempt_identity_unavailable`, before the run's deadline check. The run's reconciliation rolled back on every pass. The run stayed `running` past its active limit, holding the deployment's one admission slot, and every other owner's queued meeting failed with `admission_expired`. Clearing the gate did not help.

This is the second time the class appeared: one run's reconciliation failed the same way on every pass, so the run never reached its deadline and blocked every other meeting. The first was complexity-metrics-1 ([ADR 0003](0003-one-runs-failure-stops-only-that-run.md)), where one run's report error stopped the dispatcher itself. Per-run isolation contained that error to its run, but a budget denial in a run's reconciliation is retried on every pass, so the isolation alone could not end this run.

## Decision

- **A pause stops new authorizations only.** `check_eligible(session, run, receipt=True)` skips the pause check (`dispatch_locked` or `restore_quarantine`, both `dispatch_paused`). Every other check still applies. A call that was already sent therefore keeps its identity-verified result. Its step settles as it would without the pause, and its run waits, paused, until the gate clears. A restore quarantine also changes the deployment epoch, so a receipt in a restored database is still denied, as `execution_epoch_changed`.
- **A receipt settles the step it holds, in every branch.** When the run is `running` and the step is still `authorized` under this worker's lease, an ineligible result fails the step with the denial's code, clears its lease and records `step.failed`. The run then moves on: an invalid saved state finalizes it as before, and any other denial queues an advance, which continues the run or finalizes it if the denial persists. The receipt's own conditions (`_receipt_fence`) each name their code: `meeting_deleted`, `run_terminal`, `lease_expired`, `stale_iteration`, `stale_generation`, `execution_epoch_changed`, `run_fenced` and `active_deadline_exceeded`; saved state of an unexpected shape is `eligibility_unavailable`. A cancelled or finishing run's finalization skips its unsettled steps, as before.
- **A lapsed lease settles a step whose call has finished.** If an authorized step has no open attempt but its current claim's attempt has completed (an older receipt left it authorized), `_expire_step` fails it with `lease_expired`. Nothing is sent again. An authorized step without such an attempt is ambiguous, since a call may have been sent, so it stays as it is and its run ends at its deadline.
- **The deadline comes first.** `_reconcile_run` checks a running run's active deadline, and a regressed clock, before its leases. A run past its limit is finalized, and its admission slot freed, whatever its steps hold. An open attempt of such a run gets its honest unknown outcome from the orphan-attempt loop of `reconcile_once` once its lease ends, so its exposure stays counted.

## Consequences

- Tier 0 shows the result end to end. In `chaos_7_worker_killed_after_authorization`, the worker dies after a call was sent: the redelivered task sends nothing, and the step fails with `worker_lost_after_authorization` when its lease lapses. In `chaos_9_pause_lands_mid_call`, the paid proposal is kept, nothing is sent while paused, and meeting A resumes and ends exactly as alone. Meeting B completes in both. Before this fix chaos 9 stalled, and B failed with `admission_expired`.
- Two property tests in `backend/tests/test_run_liveness.py` hold the rule. One covers every denial code in the product's source: whichever one a receipt meets, for a result or a failed call, its step is never left authorized. The other covers every lapsed step the reconciler can find: a run past its deadline is finalized in one pass, and another owner's meeting is admitted.
- A step whose lease lapsed at a run's deadline is now skipped by the finalization (`active_deadline_exceeded`), where it was failed first as `worker_lost_after_authorization`. Its usage is reported the same way: unknown, with its reservation held.
- A pause also stops the worker's heartbeat from extending a lease. The call deadline (at most 90 seconds) is within the 150-second lease, so an in-flight receipt arrives before the lease lapses. If it ever lapses, the receipt fails the step with `lease_expired`.
- `durability_compromised` (a written marker) still discards an in-flight result and fails its run. Fix #6 (x-docs-eng-failure-ops-2) turns it into a pause under the same `receipt` rule. A transient marker-scan error therefore fails the step today, and the run's next transition sees whether the error persists.
- A run whose own reconciliation keeps raising before its deadline still waits until its deadline, which now always ends it, unless its finalization itself raises. A deterministic database error in its finalization is still retried on every pass (persistence-schema-6).
