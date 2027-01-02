# ADR 0029: Council-Quick is the first runnable council

- Status: accepted, 2026-12-20 (work item rd-7-quick-executor; IMPROVEMENT_PLAN 2.4 R1 and C1, 2.5, 3.4 and 6 Phase 1, A1.7). It closes complexity-metrics-6, complexity-metrics-7, real-llm-robustness-9 and prompt-context-engineering-7 as superseded by the redesign. (Amended 2027-01-01 by [ADR 0030](0030-a-council-decision-is-a-hashed-record-and-its-clerk-chooses-what-the-owner-reads-first.md): a new meeting pins council-quick-v2, which adds a clerk's call, and its decision is a hashed record. What this record says of council-quick-v1 holds for the runs that pinned it.)
- Scope: the new modules `orchestration/council.py`, `orchestration/council_store.py`, `orchestration/council_steps.py` and `api/council_views.py`; what this change adds to or changes in `api/assessments.py`, `api/events.py`, `api/preflight.py`, `app.py`, `configuration.py`, `deliberation/quotes.py`, `orchestration/admission.py`, `orchestration/controller.py`, `providers/http.py`, `reports/read_adapters.py`, `schemas/application.py`, `schemas/views.py` and `worker/tasks.py`; and the new tests in `backend/tests/council/` (`test_quick_e2e.py`, `test_council_spec_use.py`, `test_council_state.py`, `test_council_contract.py`, `test_council_paths.py`, `test_council_records.py`, `test_council_readers.py`, `test_council_loops.py` and `test_council_executor_behaviours.py`), `backend/tests/integration/test_council_quick_postgres.py` and `backend/tests/register/test_register_council.py`.

## Context

The audit found that the legacy pipeline hashes a policy whose limits its code re-types (complexity-metrics-6), keeps its state in the untyped `run.configuration` (complexity-metrics-7), sends models long hex IDs among decoys and rejects a whole contribution for one unknown reference (real-llm-robustness-9), and asks for verdicts before analysis, with one description of what a field means among its 43 properties (prompt-context-engineering-7). rd-2 to rd-6 built the Council's parts, which no meeting ran: the decision rule, the evidence pack and quote verifier, the stage contracts with salvage, the scripted seats, and the council tables with the protocol spec registry (ADRs 0024 to 0028).

## Decision

Council-Quick runs as an executor of its own, behind protocol `council-v1`. The docstrings of its modules state what it does, and the BEHAVIOURS table of `backend/tests/council/test_council_executor_behaviours.py` holds each behaviour that they and this record state to a test that pins it.

- **Which runs.** A run whose configuration holds `protocol_version` is a council run (`orchestration/council_store.py` `is_council`), and the configuration a council preflight freezes holds that key, with the current spec's `spec_id` and `spec_hash` (`api/preflight.py` `council_configuration`). Preflight and Start take protocol `council-v1` only when the deployment sets `ROUND_ROBIN_COUNCIL=1`. `orchestration/controller.py` `advance_run` and `finalize_run` hand a council run to `orchestration/council.py`, the T3 advance of IMPROVEMENT_PLAN 3.4, before any legacy stage.
- **The spec.** An opening's request takes its effort and output cap from the stage its run's spec pins, and a timeout of at most that stage's time ceiling and at most the spec's active time left, after the worker's margin for the receipt, when the worker claims it (`orchestration/council_steps.py` `opening_request`). The worker sends an opening with no more than the task's own time left, and not while that is under the stage's sending floor (`worker/tasks.py` `council_claim` and `sending_floor`); an opening whose claim is refused with `deadline_infeasible` is skipped. The executor refuses a spec that states what it does not apply (`orchestration/council.py` `refusal`), and a run is quarantined when its decision names another decision rule than its spec's, or is `insufficient_openings` when as many seats as the spec's quorum voted, or is not when fewer did.
- **One call per seat.** council-quick-v1 states one call per seat and no repair or failover. An opening that fails is not sent again, and its seat is left out of the decision (`worker/tasks.py` `_fail_council_opening`). council-quick-v1's quorum is 2 (board-decision-v2 rule 2); when one seat alone voted, the report shows that seat's position, labelled.
- **The contract.** The worker, not the adapter, salvages each opening's answer (`orchestration/council_steps.py` `kept_opening`), and a cell that salvage marks unsupported, such as one quoting an item its packet does not hold, stays in the kept opening as unverified.
- **State.** `orchestration/council_store.py` `CouncilRunState` is the one reader of a council run's configuration among the modules of `domain/`, `deliberation/`, `decision/` and `orchestration/council*.py`, and none of those modules writes to it; the legacy fences a council run shares record their flags there (Consequences). (Amended 2027-01-01 by [ADR 0030](0030-a-council-decision-is-a-hashed-record-and-its-clerk-chooses-what-the-owner-reads-first.md): the `decisions` row has no seal; the hash of its record, in the run's `decision.recorded` event, binds it.)
- **Reads.** `GET /api/runs/{run_id}/decision` and `GET /api/runs/{run_id}/board` give a council run's decision and Board, and answer 503 when what they read after the run and its meeting does not decode or fails a check made in reading it (`api/council_views.py`). `GET /api/runs/{run_id}/report` and `GET /api/runs/{run_id}/reports/{version}` answer 409 `council_report` for a council run the caller owns. The run view reports a council decision's readiness as ADR 0018 states for a legacy report's, with the decision's `decision_valid_through` and the timezone its report version records, the Frame's (`api/events.py` `_report_readiness`), and none for a report version whose readiness, valuation timezone or `decision_valid_through` `api/events.py` `council_validity` refuses.

## Consequences

- A legacy meeting run beside a council meeting in the same database runs its legacy stages and publishes its own report (`test_quick_e2e.py` `test_a_legacy_meeting_in_the_same_database_runs_its_own_pipeline_and_report`).
- A council run is still bounded by its legacy limits until rd-28 replaces them: the reconciler finalizes it once its configuration's `limits.active_seconds` is spent, and `orchestration/budget.py` `authorize_operation` authorizes each of its calls, keeping the reserves of the legacy finish.
- The quarantine, the fence of unreadable saved state and a clock regression at a receipt each record their flag in a council run's configuration (`report_publication_blocked`, `saved_state_unavailable` and `active_clock_invalid`).

## Known limits

- A council meeting takes no reused items or parent run yet: preflight blocks such a draft and Start refuses it (`api/preflight.py` `council_input_error`). (Amended 2027-01-02 by [ADR 0032](0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md): it takes files.)
- Preflight blocks, and Start refuses, a configuration that names a seat's model with more than the 120 characters the seats table holds, though an operator file takes 128 (`council_seat_unsupported`).
- A live council meeting sends each vendor the legacy request layout (`providers/http.py` `HTTPProvider._council_payload`); rd-11 builds the gateway adapters.
- The simulated advisers rank DEFER first and rate each option on each criterion unknown, so a simulated council meeting with no adapter given recommends no option; rd-19 makes the scripted seats the simulated default.
- A council preflight shows the legacy limits and research fields of the configuration it freezes, and not the spec's limits.
- A council run keeps the legacy finish hold, reserved at admission, until rd-28's meeting hold replaces it. The executor releases its unused money when it publishes the run's decision or ends the run with none, but for a ledger that does not verify: finalize then releases no hold, and leaves the finish hold to the reconciler's release of unused authorization (`dispatcher/service.py` `reconcile_once`), which keeps it held when the hold itself does not verify (`orchestration/budget.py` `checked_finish_hold`) or the run's saved state is flagged unreadable.
- A council opening that fails is not sent again, even when its failure shows it was never sent (an open circuit, or the task-time check just before sending); IMPROVEMENT_PLAN 4.6's one retry of such a call is rd-11's.
- A cancelled council meeting publishes no decision; the labelled partial memo is rd-25's.
- A council report has no export yet: the legacy reader that an export and a read of a calculation use refuses it, as 409 `report_invalid` (`api/artifacts.py` `create_export` and `read_calculation`); rd-34 builds the council's exports. (Amended 2027-01-01 by [ADR 0031](0031-the-owners-attestation-decides-its-cell-and-the-decision-is-computed-again.md): an owner's attestations on a finished council meeting are taken.)
- A council report version records no usage or cost yet, unlike a legacy report's `usage`.
- A legacy follow-up of a council meeting compares neither recommendation nor readiness with it: its report says the prior report is unavailable, because `orchestration/controller.py` `_parent_context` reads a parent's report with the legacy reader, which refuses a council report version.

## Earlier records

These earlier statements describe the legacy meeting, and each now carries an amendment that points here:

- [ADR 0007](0007-a-truncated-answer-is-never-sent-again-unchanged.md), "Every stage has a frozen effort, a cap and a timeout", and docs/OPERATIONS.md, "Reasoning effort and output caps";
- [ADR 0012](0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md), "Read as published", and its Consequences;
- the status of [ADR 0013](0013-every-run-executes-the-protocol-version-it-pinned.md), and docs/OPERATIONS.md's paragraph on protocol versions;
- [ADR 0018](0018-a-decision-holds-only-while-its-dated-inputs-do.md), "The report's own field carries the date";
- the scope of ADRs 0024 to 0027, a consequence of ADR 0024 and the status of ADR 0028, which said that no product path or meeting used their modules or tables yet;
- docs/OPERATIONS.md's table of settings and its paragraph on upgrades, and README.md's list of the Council's parts.

## Not chosen

- **Writing cells and quotes in the receipt (T2).** The executor writes them at C1, in the transaction that decides (T3), so an error there stops only that run and leaves the receipts committed before it (`test_quick_e2e.py` `test_an_exception_in_decide_stops_only_its_own_run_and_keeps_its_contributions`).
- **Retrying a failed opening.** A retry is a call the spec does not state; it waits for a spec that states repairs or failovers and an executor that applies them.
