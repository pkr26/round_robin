# Findings register: audit of 2026-11-29

`register.json` in this folder is the single backlog of audit findings. It has one entry for each of the 369 issues known when it was created:

- the 362 findings of the 2026-11-29 audit (`REPORT.md`, `IMPROVEMENT_PLAN.md`);
- the 7 findings of the November-17 session audit (`docs/evidence/session-audit-2026-11-17/`) that are still open and are not already in the 2026-11-29 audit.

Every entry has a stable ID and a verification status. Entries close one at a time, as the work items that fix them land, so the statuses change over time; the entry for this register itself (`audit-history-trajectory-4`) is already `passing`. Every critical and high finding, and every open November-17 finding, has an executable check that `uv run pytest -q` and the frontend tests run. Every other entry gains its check when the work item that owns it ports the audit's probe (`needs-port`), or first reproduces it (`needs-reproduction`).

Every audit and every fix starts from this register. A finding is never dropped, renamed or reused, and a new finding gets a new entry with its own source.

## History maps

`history` in `register.json` resolves every earlier ID to an entry:

- `session-audit-2026-11-17`: all 12 November-17 IDs.
  - 7 have their own entry.
  - 3 are the same defect as a 2026-11-29 finding: SESSION-E02 is `claims-discussion-3`, SESSION-EVAL-01 is `visual-api-views-3`, and SESSION-EVAL-02 is `visual-core-3`.
  - 2 no longer reproduce: SESSION-E01 and SESSION-E03.
- `audit-2026-11-29-merged`: the 185 IDs that the 2026-11-29 audit merged into another finding as duplicates (for example `persistence-schema-1` into `complexity-metrics-1`). Each names the entry that carries it.
- `audit-2026-11-27`: the 24 items of the November-27 audit (`docs/APPLICATION_AUDIT_2026-11-27.md`, tracked until now in `docs/APPLICATION_REMEDIATION.md`). Each lists the entries that carry it forward, quoting the audit's own reference to it, with its status in `APPLICATION_REMEDIATION.md` and in the 2026-11-29 re-check (REPORT.md section 5.10).

## What an entry holds

| Field | Meaning |
|---|---|
| `id` | The finding's stable ID, as in the audit kit or the November-17 archive. |
| `source` | `audit-2026-11-29` or `session-audit-2026-11-17` (see `sources`). |
| `title`, `severity` | The audit's own text and severity. For November-17 findings, P1 is `high` and P2 is `medium`. |
| `class` | The audit's class, verbatim. Most values are the IMPROVEMENT_PLAN §7.2 classes (`a`, `a1`, `a2`, `b`, `c`), sometimes with a qualifier such as `a1 (process)`, `a-process` or `c-visual`. Others are the kit's disposition for a whole group: "fix when the module is touched, or delete with it", "unverified-low: reproduce first" or "see severity". Values marked "(class assigned by Claude; confirm)" come from the audit's gap round; values marked "(class assigned by the register; confirm)" were assigned to November-17 findings when the register was created. |
| `fix_order` | The position in IMPROVEMENT_PLAN §7.4, or `null`. It must match §7.4 exactly, in both directions. |
| `status` | The verification status (below). |
| `test` | The linked executable check: `backend/tests/...py::function` (or `...py::Class::function`) for pytest, or `frontend/tests/...test.tsx::<title>` for Vitest. |
| `probes` | The audit's reproduction scripts and recorded outputs. For `audit-2026-11-29` they are relative to the audit kit, which stays outside the repository (`.local/audit-2026-11-29/` in the owner's checkout). For `session-audit-2026-11-17` they are relative to the repository root. |
| `location` | The audit's file and line. |
| `audit_status` | The audit's own verdict: `confirmed` or `unverified-low` for the main review, the gap round's own value for gap-round findings, and, for November-17 entries, a sentence that records when the finding was re-confirmed open. |
| `theme` | The medium theme of IMPROVEMENT_PLAN §7.6, or `null`. |
| `evidence` | A link or note that proves a closure or a reproduction attempt. |
| `live_check` | The live probe or acceptance that settles the finding, or the part of it that no offline check can settle. Required for `requires-live-conformance`. An open entry with an offline check may also name one, as `gap-vendor-schema-1` does: its offline check proves only that the rejected bounds are no longer sent. |
| `closed_by` | For a closed status: the work item or pull request that closed it. |
| `notes` | Anything a later fixer needs, such as how an unverified low was reproduced, or which part of a finding its check does not yet cover. |

Every entry has exactly these fields, in this order. `backend/tests/audit_register.py` rejects anything else.

## Statuses

Open:

- `expected-failure`: the finding has a strict executable check that fails while the defect exists. The binding runs it as `xfail(strict=True, raises=DefectStillPresent)`.
- `requires-live-conformance`: only a live vendor call or a real user can settle the finding, and this programme stays offline. The entry names its `live_check`. If it also links an offline check, that check runs exactly like an `expected-failure` one.
- `needs-port`: the audit's probe is not yet ported into the suite. Only medium and low findings may wait here.
- `needs-reproduction`: an unverified low (`audit_status` is `unverified-low`). It must be reproduced before any work.

Closed:

- `passing`: the same linked test now passes and asserts the corrected behaviour. `closed_by` names the fix.
- `superseded-by-redesign`: a class (b) finding. It is never patched in legacy code. It closes when its acceptance test on the new path passes; `test` links that acceptance test, `evidence` says why it covers the finding, and the legacy check is deleted with its code.
- `not-reproducible`: a reproduction attempt shows the defect is gone. `evidence` links the attempt; `test` is `null`.
- `removed-with-subsystem`: a class (c) finding whose code was deleted (decisions D2 to D5). `evidence` links the deletion; `test` is `null`.

## Moving between statuses

| From | To | What the change must contain |
|---|---|---|
| `needs-reproduction` | `needs-port`, `expected-failure` | The reproduction, recorded in `notes`. Moving to `expected-failure` also adds the strict check. |
| `needs-reproduction` | `not-reproducible` | The failed reproduction attempt, linked in `evidence`. |
| `needs-port` | `expected-failure` | The ported strict check, linked in `test`. |
| `needs-port` | `passing` | For an item that ports and fixes in one change: the ported check, shown to fail on the parent commit for the audit's stated reason (record the command and its `DefectStillPresent` message in `evidence`), and the fix that makes it pass. |
| `needs-port` | `not-reproducible` | The port that shows the defect is gone, linked in `evidence`. |
| `expected-failure` | `passing` | The fix. The linked test is the same test with its assertions unchanged or stronger; only the status changes in this file. |
| `needs-port`, `expected-failure`, `requires-live-conformance` | `superseded-by-redesign` | For class (b): the new path's acceptance test, its `evidence`, and deletion of any legacy check together with the legacy code. |
| any open status | `removed-with-subsystem` | For class (c): the deletion of the code and of its check, linked in `evidence`. |
| `requires-live-conformance` | `expected-failure`, `passing`, `not-reproducible` | The recorded live result, linked in `evidence`. |
| any closed status | an open status | Only with a written reason in `notes`, when a regression is found that the linked test missed. Strengthen the test in the same change. |

Each work item flips only the entries it owns, one entry for each finding it fixes. Every closure links the item or pull request in `closed_by`, as IMPROVEMENT_PLAN §7.1 requires. If an entry's `notes` say its check does not yet cover part of the finding, the item that fixes the finding strengthens the check to cover that part before it flips the entry.

### When a subsystem or a flag is removed

- **A deleted subsystem (D2 to D5).** Each entry whose check needs the deleted code moves in the same change. If the defect lived only in the deleted code, it moves to `removed-with-subsystem`, with the deletion in `evidence`, and its check is deleted. If the same defect class can still occur in surviving code (for example a lease or tombstone that any work kind can leave), the check is first rewritten against the surviving code and keeps its status; a `passing` entry stays `passing` only if the rewritten check passes. Checks that depend on one subsystem live in that subsystem's module (`test_register_visual.py`, `test_register_research.py`, `test_register_study.py`, `test_register_hosted.py`), so a deletion touches only that module.
- **The removed `ROUND_ROBIN_REAL_MODEL_V0` flag.** Class (a2) checks set the flag. When the Council path replaces the interim patches and the flag is deleted, each (a2) entry either moves to `superseded-by-redesign`, linking the new path's acceptance test, or keeps its check with the flag line removed, if that behaviour became the default. In both cases the corrected-behaviour assertions stay at least as strong.

## Writing a strict check

- **Assert the corrected behaviour, never the defect.** Use `assert_corrected(condition, message)` from `audit_register` (backend) or `assertCorrected` from `frontend/tests/register/register.ts` (frontend) for the assertion that names the defect, in the test body itself (not in a fixture). While the defect exists that assertion raises `DefectStillPresent`, which is the only failure that counts as expected. Arrange-and-act steps use plain `assert` or `expect`: if the setup breaks, the test fails for real instead of hiding as an expected failure.
- **Mark it with the finding:** `@finding("<id>")` in pytest, or `registeredTest(import.meta.url, "<id>", "<title>", body)` in Vitest, called at the top level of the file. Never add your own `xfail`, `skip` or `skipif`, never call `pytest.xfail()` or `pytest.skip()`, and in a file with registered frontend cases never use `describe`, `.skip`, `.only`, `.todo`, `.fails`, `skipIf`, `runIf`, `.concurrent` or `.sequential`: the register status decides how a check runs.
- **Port the audit's probe:** reproduce the failure scenario the probe recorded, so the check fails for the audit's stated reason. The probe sources stay in the kit; the entry links them.
- **Flipping changes no assertion.** When the fix lands, the same test passes. Change only the status, `closed_by` and, where useful, `evidence`. If the fix changes an interface the test uses, adapt the arrangement in the same change and keep every corrected-behaviour assertion at least as strong.
- **Class (a2) checks set `ROUND_ROBIN_REAL_MODEL_V0=1`.** IMPROVEMENT_PLAN §7.2 puts those interim patches behind that flag, so the check asserts the corrected behaviour with the flag on.
- **Helpers from other test modules are allowed.** Moving or deleting such a module breaks collection, which fails the suite, so the register test must be updated in the same change. Shared arrangement lives in `backend/tests/register/register_support.py`.
- **Where the checks live.** Backend checks are in `backend/tests/register/`, grouped by area, with one module for each optional subsystem. Frontend checks are in `frontend/tests/register/`. Every Vitest file there must load app source: `pnpm audit:full` runs Vitest with source coverage (`ROUND_ROBIN_SOURCE_COVERAGE=1`), and `frontend/tests/setup.ts` then fails any test file that instruments no app source.

## How the suite enforces it

`backend/tests/conftest.py` installs `backend/tests/audit_register.py` in every pytest run, including `uv run pytest -q`, which CI runs through `scripts/verify.py`.

The run stops with a usage error, before any test runs, when:

- the register breaks its structural rules;
- a test names an unknown finding;
- a test claims an entry that links a different test (so two tests cannot share one finding);
- a registered test file or function is missing or has lost its `@finding` marker (checked from the source, so it holds even when `-k`, `--lf` or a `::` selector narrows the run);
- a registered test under a directory or whole-file argument of the run was not collected: a name outside pytest's file, class or function patterns, a conftest `collect_ignore` or an `--ignore`, or a module-level `pytest.skip` or `importorskip` (not checked under `--lf`, which skips whole files on purpose; to leave registered checks out of a run on purpose, select paths or node IDs, or use `-k` or `--deselect`);
- a registered test carries its own `xfail`, `skip` or `skipif` marker, including a module-level `pytestmark`;
- a test is linked to an entry whose status links no test;
- a registered test was collected but then dropped from the run without being deselected (`-k`, `-m`, `--deselect`, `--lf` and `--sw` deselect openly and are allowed).

A registered test then fails the run when:

- it is `expected-failure` or `requires-live-conformance` and passes (strict XPASS);
- it is `expected-failure` or `requires-live-conformance` and fails with anything other than a `DefectStillPresent` raised by a failing `assert_corrected` call in the test body: another error, a `DefectStillPresent` raised in a fixture or raised directly, or an imperative `pytest.xfail()`;
- it is `passing` or `superseded-by-redesign` and fails, calls `pytest.xfail()`, or passes without calling `assert_corrected`, or after catching a `DefectStillPresent` that one of its `assert_corrected` calls raised;
- it skips at run time;
- the run ends without a result for it (for example after `pytest.exit(returncode=0)` in another test).

CI runs the suite in one process. Under pytest-xdist each worker applies these rules to its own share: a usage error stops the run as an `INTERNALERROR`, and the check that every selected registered test produced a result is not made, because no single process sees every result.

`--runxfail` runs expected failures as plain tests, which shows each `DefectStillPresent` message. The run's summary prints the register's counts by status after the usual `xfailed` count.

`backend/tests/register/test_register_integrity.py` keeps the register complete. It checks:

- all 369 entries, once each, and the digest of the 362 audit IDs;
- the three history maps: every November-17 ID, every merged duplicate (with its own digest) and every November-27 item resolves;
- `fix_order` against IMPROVEMENT_PLAN §7.4;
- these status rules, including that every critical, high and open November-17 finding has an executable check;
- that every linked pytest and Vitest check exists, and that every registered frontend file matches Vitest's `include` in `frontend/vitest.config.mts`;
- that the binding fails closed in every case above, and still allows deliberate narrowing (`-k`, a node ID, `--deselect`, `--collect-only`, a whole-file argument, `--lf`). It runs a small separate pytest project for each case.

Frontend checks run under Vitest in `pnpm --filter @round-robin/web test`, which `pnpm audit:full` runs. `registeredTest` reads this register and applies the same semantics: a strict expected failure that passes fails, only a `DefectStillPresent` thrown by a failing `assertCorrected` counts as expected, and a passing case must call `assertCorrected` with every call holding. The binding's self-tests, at the end of `frontend/tests/register/live-workspace.test.tsx`, prove those rules. Vitest has no expected-failure outcome, so it reports a registered expected failure as a passed case; the register's statuses, not Vitest's counts, say which cases are expected failures. Python cannot watch a Vitest run, so the frontend rules that `test_register_integrity.py` applies (`frontend_test_defined` in `backend/tests/audit_register.py`) are read from the source text: they cannot see a case written inside a block that never runs, and a reviewer checks registered frontend files for that.
