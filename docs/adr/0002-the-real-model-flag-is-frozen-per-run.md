# ADR 0002: The real-model flag is frozen into each run at preflight

- Status: accepted, 2026-12-13 (work item x-real-llm-robustness-1, the audit's fix #9)
- Scope: `ROUND_ROBIN_REAL_MODEL_V0` and every interim class (a2) patch behind it (IMPROVEMENT_PLAN 4.1 and 7.2): fixes #9 to #12 and the per-vendor schema allowlist (x-gap-vendor-schema-1)

## Context

IMPROVEMENT_PLAN 7.2 puts the Phase-0 real-model patches behind one switch, so that real meetings can start while the Council is built. Each patch is deleted when its replacement lands. Several items reuse the switch, both in the adapters (validation, instructions, packets, schemas) and in orchestration (failover, the finishing reserve).

A run lasts minutes to hours, survives restarts of the API, dispatcher and workers, and authorizes its paid calls one at a time. If each patch read the environment when it ran, a run started under one setting could finish under another. An adapter could then reject an answer that the run's earlier steps were told was acceptable, and the request contract frozen at Start would no longer describe what is sent.

## Decision

- The environment is read once, into `Settings.real_model_v0` (`configuration.py`). Only the exact value `1` turns it on.
- Preflight freezes it. `run_configuration` adds `real_model_v0: true` to the run's configuration and binds the flagged request contract (`request_contract(True)`), and Start refuses a preflight whose configuration no longer matches (`preflight_stale`). With the flag off the key is absent, so the configuration and the request-contract hash are exactly what they were before the flag existed.
- Everything after Start reads the frozen value, never the environment. Orchestration and the API's clarification path call `run_uses_real_model_v0(run.configuration)`. The adapters read `ProviderRequest.real_model_v0`, which `worker/tasks.py` `build_request` fills. The flag is never sent to a model.
- A live dispatch checks the run's frozen contract against the code for the run's own flag (`orchestration/configuration.py`). A run therefore keeps its behaviour when the operator restarts with the flag flipped, and an edited frozen flag fails closed with `frozen_request_contract_changed`.
- Tier 0's baseline measures the product with the flag off. `--check` and `--record` refuse the flag. A run without them measures the flagged product, and its wire probe sends the same flag as its meetings.

## Consequences

- Every (a2) patch is a branch on the frozen value, and its test sets `ROUND_ROBIN_REAL_MODEL_V0=1` before the run is seeded (REGISTER.md, 'Writing a strict check'). `backend/tests/test_real_model_v0_flag.py` proves the freeze: flipping the environment mid-run changes nothing, a flag change between preflight and Start is refused, each live run verifies under its own contract, and after the API restarts with the flag flipped, the owner's clarification is still checked against the run's frozen ceiling, in both directions.
- The test suite runs with the flag off whatever the shell exports (`backend/tests/conftest.py` removes it), so a flagged behaviour is tested only where a test turns the flag on.
- Code the flag does not cover behaves the same for every run. Public research (off by default, D3) keeps its standard fit check: it adds a passage only while the proposal packet it measures stays within 48,000 bytes. The study runner, which is retired under D5, builds its requests without the flag.
- A later patch that changes what a flagged request sends or accepts extends the flagged section of `request_contract`, so that flagged runs frozen before it fail closed instead of silently changing.
- When token budgets (A1.3) and the Council replace the patches, the flag, its key and these branches are deleted together. Each (a2) register entry then moves as REGISTER.md, 'The removed ROUND_ROBIN_REAL_MODEL_V0 flag', describes.
