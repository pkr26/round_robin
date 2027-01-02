# Findings register: audit of 2026-11-29

`register.json` in this folder is the single backlog of audit findings. It has one entry for each of the 369 issues known when it was created:

- the 362 findings of the 2026-11-29 audit (`REPORT.md`, `IMPROVEMENT_PLAN.md`);
- the 7 findings of the November-17 session audit (`docs/evidence/session-audit-2026-11-17/`) that are still open and are not already in the 2026-11-29 audit.

Every entry has a stable ID and a verification status. Entries close one at a time, as the work items that fix them land, so the statuses change over time; the entry for this register itself (`audit-history-trajectory-4`) is already `passing`. Every critical and high finding, and every open November-17 finding, has an executable check that `uv run pytest -q` and the frontend tests run. Every other entry gains its check when the work item that owns it ports the audit's probe (`needs-port`), or first reproduces it (`needs-reproduction`).

Every audit and every fix starts from this register. A finding is never dropped, renamed or reused, and a new finding gets a new entry with its own source. Every closed entry carries a receipt from the run that proved it, in `receipts/` (see [Closure receipts](#closure-receipts)).

The register is at schema version 2. Besides the entries it holds three sections that are never counted as findings: the programme's `milestones`, the re-enable `gates` of the quarantined subsystems, and the `live_checks` that only a live model, a real user or a real vendor can settle (see [Milestones, gates and live checks](#milestones-gates-and-live-checks)).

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
| `class` | The audit's class, verbatim. Most values are the IMPROVEMENT_PLAN §7.2 classes (`a`, `a1`, `a2`, `b`, `c`), sometimes with a qualifier such as `a1 (process)`, `a-process` or `c-visual`. Others are the kit's disposition for a whole group: "fix when the module is touched, or delete with it", "unverified-low: reproduce first" or "see severity". Values marked "(class assigned by Claude; confirm)" come from the audit's gap round; values marked "(class assigned by the register; confirm)" were assigned to November-17 findings when the register was created. The binding reads the class's kind from its start, so every value must begin with one of these. |
| `fix_order` | The position in IMPROVEMENT_PLAN §7.4, or `null`. It must match §7.4 exactly, in both directions. |
| `status` | The verification status (below). |
| `test` | The linked executable check: `backend/tests/...py::function` (or `...py::Class::function`) for pytest, or `frontend/tests/...test.tsx::<title>` for Vitest. For a `superseded-by-redesign` entry it is the new path's closing test. |
| `legacy_check` | `null`, or the legacy-bound check of a finding that the redesign supersedes (same format as `test`). It carries the same `@finding` marker and always runs as a strict expected failure (see [Superseded findings and their legacy checks](#superseded-findings-and-their-legacy-checks)). Only a `superseded-by-redesign` entry, or one re-opened from it (`expected-failure`, `requires-live-conformance`), may keep one. |
| `probes` | The audit's reproduction scripts and recorded outputs. For `audit-2026-11-29` they are relative to the audit kit, which stays outside the repository (`.local/audit-2026-11-29/` in the owner's checkout). For `session-audit-2026-11-17` they are relative to the repository root. |
| `location` | The audit's file and line. |
| `audit_status` | The audit's own verdict: `confirmed` or `unverified-low` for the main review, the gap round's own value for gap-round findings, and, for November-17 entries, a sentence that records when the finding was re-confirmed open. |
| `theme` | The medium theme of IMPROVEMENT_PLAN §7.6, or `null`. |
| `evidence` | A link or note that proves a closure or a reproduction attempt. |
| `live_check` | The live probe or acceptance that settles the finding, or the part of it that no offline check can settle. Required for `requires-live-conformance`. An open entry with an offline check may also name one, as `gap-vendor-schema-1` did: its offline check proves only that the rejected bounds are no longer sent. It keeps that field until the item that closes the entry moves the live half to a `live_checks` row, as x-gap-vendor-schema-1 moved that one to LC-7. A closed entry keeps no `live_check`: a live half that is still unsettled moves to a row, and a recorded live result that settled the entry is linked in `evidence`. |
| `item_key` | The key of the work item in the fix programme's master plan that owns the entry, for example `x-budget-admission-1`. It was filled once from the plan's revision 2 (programme records, `.local/fix-cycle/plan/master.json`), and the lead updates it whenever the plan changes. |
| `closed_by` | For a closed status: the key of the work item that closed it, never a pull request or a commit (those go in `evidence`). It equals `item_key`, unless `notes` record the reassignment (see [Ownership](#ownership)). |
| `notes` | Anything a later fixer needs, such as how an unverified low was reproduced, which part of a finding its check does not yet cover, or which `live_checks` row holds its live half. |

Every entry has exactly these fields, in this order. `backend/tests/audit_register.py` rejects anything else.

## Statuses

Open:

- `expected-failure`: the finding has a strict executable check that fails while the defect exists. The binding runs it as `xfail(strict=True, raises=DefectStillPresent)`.
- `requires-live-conformance`: only a live vendor call or a real user can settle the finding, and this programme stays offline. The entry names its `live_check`. If it also links an offline check, that check runs exactly like an `expected-failure` one.
- `needs-port`: the audit's probe is not yet ported into the suite. Only medium and low findings may wait here.
- `needs-reproduction`: an unverified low (`audit_status` is `unverified-low`). It must be reproduced before any work.

Closed:

- `passing`: the same linked test now passes and asserts the corrected behaviour. `closed_by` names the item that fixed it.
- `superseded-by-redesign`: a finding the redesign replaces instead of patching: a class (b) finding, an (a2) patch whose replacement landed (see [When a subsystem or a flag is removed](#when-a-subsystem-or-a-flag-is-removed)), or a low in superseded code. It is never patched in legacy code. It closes when its acceptance test on the new path passes: `test` links that test, which carries `@finding` and calls `assert_corrected`, and `evidence` says why it covers the finding. Its legacy-bound check, if it has one, moves to `legacy_check` and keeps running until the item that deletes the legacy code deletes it.
- `not-reproducible`: a reproduction attempt shows the defect is gone. `evidence` links the attempt; `test` is `null`.
- `removed-with-subsystem`: the finding's code was deleted under a recorded decision (see [Closure mapping for deleted code](#closure-mapping-for-deleted-code)). `evidence` names the deleting item and the decision; `test` and `legacy_check` are `null`.

## Moving between statuses

| From | To | What the change must contain |
|---|---|---|
| `needs-reproduction` | `needs-port`, `expected-failure` | The reproduction, recorded in `notes`. Moving to `expected-failure` also adds the strict check. |
| `needs-reproduction` | `not-reproducible` | The failed reproduction attempt, linked in `evidence`. |
| `needs-port` | `expected-failure` | The ported strict check, linked in `test`. |
| `needs-port` | `passing` | For an item that ports and fixes in one change: the ported check, shown to fail on the parent commit for the audit's stated reason (record the command and its `DefectStillPresent` message in `evidence`), and the fix that makes it pass. |
| `needs-port` | `not-reproducible` | The port that shows the defect is gone, linked in `evidence`. |
| `expected-failure` | `passing` | The fix. The linked test is the same test with its assertions unchanged or stronger; only the status changes in this file. |
| `expected-failure`, `requires-live-conformance` | `superseded-by-redesign` | The new path's passing acceptance test, linked in `test`, and its `evidence`. The check the entry linked until then moves, unchanged, to `legacy_check` while its legacy code exists; otherwise it is deleted with that code. |
| `needs-port` | `superseded-by-redesign` | For a medium or low finding: the new path's passing acceptance test, linked in `test`, and the kit probe's reproduction at the item's base (the command and what it showed), recorded in `evidence`. |
| `passing` (an (a2) entry) | `superseded-by-redesign` | When the flag's replacement lands: the new path's acceptance test, linked in `test`, asserting the same corrected behaviour at least as strongly. The flagged check is deleted with the flag (see [When a subsystem or a flag is removed](#when-a-subsystem-or-a-flag-is-removed)). |
| `superseded-by-redesign` with a `legacy_check` | `superseded-by-redesign`, `legacy_check` `null` | Only in the change that deletes the legacy code the check exercises, which deletes the check too. `evidence` gains "deleted with code" and names the deleting item. |
| any open status, or `passing` | `removed-with-subsystem` | The deletion of the code and of its checks, under the closure mapping below, with the evidence it requires. |
| `requires-live-conformance` | `expected-failure`, `passing`, `not-reproducible` | The recorded live result, linked in `evidence`. A closed status clears `live_check`, and a part that the live result left unsettled becomes a `live_checks` row. |
| any closed status | an open status | Only with a written reason in `notes`, when a regression is found that the linked test missed. Strengthen the test in the same change. A re-opened superseded entry keeps its `legacy_check`. |

Each work item flips only the entries it owns (their `item_key`), one entry for each finding it fixes. Every closure names the closing item in `closed_by` and records its proof in `evidence`, as IMPROVEMENT_PLAN §7.1 requires. The same change records the entry's receipt whenever it closes the entry or changes a closed entry's `status`, `test`, `legacy_check` or `closed_by` (see [Closure receipts](#closure-receipts)). If an entry's `notes` say its check does not yet cover part of the finding, the item that fixes the finding strengthens the check to cover that part before it flips the entry.

### Ownership

`item_key` names the master-plan item that owns each entry, so the register says which item closes what. A closure by any other item (`closed_by` differs from `item_key`) must record "Reassigned from <item_key> to <closed_by>" in `notes`, with the reason; the binding refuses the register otherwise. When the plan moves a finding to another item, the lead updates `item_key` in the same change as the plan.

### Superseded findings and their legacy checks

A class (b) finding is never patched in legacy code (IMPROVEMENT_PLAN §7.1). It closes as `superseded-by-redesign` when the redesign step that replaces its code lands: `test` points at that step's closing test on the new path, which carries `@finding("<id>")` and calls `assert_corrected`, and the binding runs it as a plain test that must pass. The check that the entry linked until then, which drives the legacy code, moves unchanged to `legacy_check`. The binding runs a `legacy_check` as `xfail(strict=True, raises=DefectStillPresent)` whatever the entry's status, under the same rules as an `expected-failure` check:

- while the legacy code still has the defect, it fails with a `DefectStillPresent` from a failing `assert_corrected` in its body, and the run stays green;
- if it passes, the run fails (strict XPASS): a superseded finding's legacy code is never patched, and a check that stops reproducing must be investigated, not left in place;
- any other failure fails the run, exactly as for an expected failure.

The legacy check stays until the item that deletes the legacy code it exercises deletes it, in the same change, and clears the field with "deleted with code" evidence naming that item: rd-43 for the legacy UI, rd-42 for the legacy engine, the D2 items for the visual subsystem, and d5-retire-study-runner for the study runner. A class (b) finding always closes this way, even when its own item also deletes the legacy code.

### Closure mapping for deleted code

`removed-with-subsystem` covers every finding whose code the programme deletes under a recorded decision (IMPROVEMENT_PLAN §7.1 step 1 and §7.7, "deleted with code"):

| Decision | What it deletes | Deleting items |
|---|---|---|
| `D2` | The visual, image and native subsystem (IMPROVEMENT_PLAN §8 D2, §3.2) | d2-visual-removal, d2-visual-removal-backend, d2-visual-removal-migration |
| `D5` | The study runner and the sample world (§8 D5, §3.2) | d5-retire-study-runner, rd-39-remove-sample-world |
| `legacy-UI retirement` | The legacy UI and the frozen legacy reader's routes (§3.2 rewrite rows, §6 Phase 4) | rd-43-retire-legacy-ui, after rd-41 exports the legacy reports |
| `legacy-engine retirement` | The legacy engine: synthesis, audit and correction path, the frozen legacy reader and `legacy_tests/` (§3.2, §6 Phase 4) | rd-42-retire-legacy-engine, after rd-41, rd-43, rd-54 and rd-55 (and the other prerequisites its plan entry lists) |

The rules, which the binding enforces:

- It is allowed for class (c) findings, and for lows whose class is "fix when the module is touched, or delete with it" or "unverified-low: reproduce first". Every other class is refused.
- A class (c) finding's qualifier names its subsystem. A visual one (`c-visual`, `c (visual)`) is deleted only under D2, which its `evidence` names. A research or hosted one (`c-research`, `c (research)`, `c-hosted`, `c (hosted)`) never closes this way, because D3 and D4 delete nothing: it is fixed where the fix is contained, or carried by a re-enable gate (IMPROVEMENT_PLAN §7.1).
- A class (b) finding never closes as `removed-with-subsystem`. It closes as `superseded-by-redesign` on its new-path test, even when its item also deletes the legacy code.
- `evidence` names the deleting item (the `closed_by` value) and the decision, in the words of the table's first column.
- For an unverified low, `evidence` also records its reproduction at the deleting item's base, in a sentence that starts "Reproduced at <item>'s base: ..." ("Not reproduced at ..." does not count), or the note that its target was "already absent" there. A low that does not reproduce closes as `not-reproducible` instead.

Decisions D3 (public web research) and D4 (hosted mode) keep those subsystems off but delete nothing; their defects become re-enable gates (below), not removals. A new deletion decision is added to this table and to `DELETION_DECISIONS` in `backend/tests/audit_register.py` together.

### When a subsystem or a flag is removed

- **Deleted code (D2, D5, and the legacy UI and engine retirements).** Each entry whose check needs the deleted code moves in the same change, under the [closure mapping](#closure-mapping-for-deleted-code). If the defect lived only in the deleted code, an entry that the mapping allows (class (c), or a low marked "fix when the module is touched, or delete with it" or "unverified-low: reproduce first") moves to `removed-with-subsystem`, with the deletion in `evidence`, and its check is deleted. A class (b) entry closes as `superseded-by-redesign` on its new-path test instead, and its legacy check is deleted with the code. Entries of every other class are re-pointed at surviving code or the new path before the deletion (for the legacy engine and UI, the rule below says how). If the same defect class can still occur in surviving code (for example a lease or tombstone that any work kind can leave), the check is first rewritten against the surviving code and keeps its status; a `passing` entry stays `passing` only if the rewritten check passes. D3 and D4 delete nothing, so the research and hosted checks stay. Checks that depend on one subsystem live in that subsystem's module (`test_register_visual.py`, `test_register_research.py`, `test_register_study.py`, `test_register_hosted.py`), so a deletion touches only that module.
- **The removed `ROUND_ROBIN_REAL_MODEL_V0` flag.** Class (a2) checks set the flag. When the Council path replaces the interim patches and the flag is deleted, each (a2) entry either moves to `superseded-by-redesign`, linking the new path's acceptance test, or keeps its check with the flag line removed, if that behaviour became the default. In both cases the corrected-behaviour assertions stay at least as strong.
- **The legacy engine and UI retirement.** Before rd-42 deletes a module, every entry whose `test` or `legacy_check` imports it is re-pointed (rd-55 does this, finding them by an import scan rather than by name): (a2) entries move to `superseded-by-redesign` on their replacement, with a registered check that asserts the same corrected behaviour on the Council path; (a1) entries move to a check against the kept module or the Council path, and a `passing` entry stays `passing` only if that check passes. The `legacy_check` fields of class (b) entries stay for rd-42, which deletes them with their code as described above. After rd-55 only class (b) legacy checks still import a module on rd-42's deletion list.

### Narrowing a check, and live halves

An item that closes a critical or high entry may narrow its registered check only to the finding's "Closes by" condition in IMPROVEMENT_PLAN §7.3. The narrowed-out half that only a live model, a real user or a real vendor can settle becomes a `live_checks` row, settled by a named blocked-live item, and the entry's `notes` name the row. Every other change to a check keeps its corrected-behaviour assertions at least as strong. The same applies when an open entry with a `live_check` closes on its offline check: its live half moves to a row.

## Closure receipts

A closure is recorded only by running its checks. The November-17 repair-record generator (SESSION-TOOL01) parsed saved text logs and then hashed the current source, so old green logs could certify changed, even invalid, source that no recorded command had run. It is retired, and every closed entry now carries a receipt: `receipts/<entry-id>.json` in this folder, written by `scripts/record_closure.py` (its logic is in `backend/tests/register/receipts.py`).

**What a receipt holds.** The entry it proves and the closure it was recorded for (`status`, `test`, `legacy_check`, `closed_by`); the inputs hash; the time; the Python version and platform; and every run: its command, the exit status it had to have, the exit status it had, its start time and duration, the test node IDs it ran with their outcomes, the sha256 of any file it ran that the inputs hash does not cover (a kit probe outside the repository), the sha256 of its output and the output's last lines. Paths are shown relative to the repository, the temporary directory or the home directory, never as absolute machine paths.

**The inputs hash** is a sha256 over one `mode object-ID path` record for every staged file outside the receipts directory, sorted by path. It leaves out the receipts directory and nothing else: a change to any other file's content, mode or path, an added file or a removed one, changes it. A receipt recorded on a staged tree therefore matches the commit made from that tree, whatever receipts the commit adds.

**Recording.** Fix the finding, flip the entry to its closed status, stage everything, then run:

```sh
uv run python scripts/record_closure.py record <entry-id> [--probe CMD] [--probe-fails CMD] [--run CMD]
```

It runs the entry's linked test itself, together with its legacy check if it has one: pytest for a backend check, which must pass (a legacy check must still be an expected failure), or Vitest for a frontend case. `--probe` runs an audit probe that must exit 0. `--probe-fails` runs one that demonstrated the defect and must now exit non-zero, for example because its target is gone. `--run` binds another check that must exit 0, such as Tier 0 or a chaos scenario. An entry that links no test (`not-reproducible`, `removed-with-subsystem`) names at least one of these. The recorder takes the inputs hash before the first command and checks it again after the last one. It refuses, and writes nothing, when:

- the entry is unknown or open;
- any file outside the receipts directory is unstaged or untracked (receipt files may be dirty, so one recording never changes the inputs of another);
- a command exits otherwise than required, or the linked test or legacy check did not run with the required outcome;
- the inputs changed during the run, in the working tree or in the index.

It never reads a saved log, and nothing lets it record one.

**Who records it.** The fixer records the receipts on the frozen staged tree, before the official run, so the tree that the official run tests is exactly the one that is committed. The tester records them again on the same tree, in a copy, and the inputs hash must come out the same. A receipt that the tester records may replace the fixer's, because the commit's inputs do not change. A copy exported without git metadata cannot be recorded from: make it a git work tree whose index holds the frozen tree first.

**What enforces it.**

- `backend/tests/register/test_closure_receipts.py`, in every suite run: every closed entry has exactly one valid receipt for the closure the register now records, every run in it exited as required, and the receipts directory holds nothing else.
- CI's `receipts` job, `python scripts/record_closure.py check`, with two commits checked out (`fetch-depth: 2`). It compares HEAD with its first parent (a root commit with an empty tree) and fails when:
  - an entry that HEAD closes, or whose `status`, `test`, `legacy_check` or `closed_by` HEAD changes, has no receipt whose inputs hash equals HEAD's tree without the receipts directory;
  - a receipt that HEAD adds or changes was recorded on other inputs;
  - any closed entry has no valid receipt, or a receipt belongs to no closed entry (delete it with the change that re-opens its entry);
  - a `legacy_check` is cleared without evidence that says "deleted with code" (the evidence also names the deleting item, which the reviewer checks);
  - the parent commit is not in the clone.
  `--base` and `--head` compare any two trees, for example a staged tree (`git write-tree`) with HEAD before committing.
- The binding runs every closed entry's linked test in every suite run, so a regression after the closure fails there.

A receipt shows that the recorder ran the checks on exactly these inputs. It cannot stop anyone from writing a false receipt by hand; the reviewer and tester record again, and CI runs every closed entry's linked test. CI checks only the commit it is given against its parent, so each work item is one commit.

## Milestones, gates and live checks

These top-level sections of `register.json` are never counted as findings: the register holds 369 entries however many rows they have, and the run summary counts them on a line of their own. Each row has exactly the fields below, in this order, and an ID that is unique in its section.

`milestones`: the programme's milestones (IMPROVEMENT_PLAN §6 and §7.4).

| Field | Meaning |
|---|---|
| `id` | `M1`, `M2`, and `MR-0a` to `MR-4` for the meeting reviews that end Phases 0a to 4. |
| `title`, `condition` | What the milestone is, and the condition that reaches it. |
| `status` | `open`, `reached` or `blocked` (for example by a live dependency that this programme cannot meet offline). |
| `recorded_by` | The item that records the milestone, named in advance where the plan names one, and required once the status is `reached` or `blocked`. |
| `evidence` | Required once the status is `reached` or `blocked`: what was recorded, and where. |

The rows: M1, calibration and the ten real meetings (Phase 0b's acceptance A0b.1 to A0b.7, as IMPROVEMENT_PLAN §7.4 places it), run by x-audit-history-trajectory-1-live; M2, safe to change the protocol once fixes #17 and #18 have landed, recorded by x-orchestration-control-8; and one meeting review for each of Phases 0a to 4, in which the owner reads ten recorded transcripts and writes one line in the value ledger.

`gates`: re-enable gates for the subsystems that decisions D3 (public web research) and D4 (hosted mode) keep off. Created empty; the items that record gates fill it.

| Field | Meaning |
|---|---|
| `id` | `G-research-<n>` or `G-hosted-<n>`. |
| `subsystem` | `research` or `hosted`. |
| `title`, `condition` | The defect that stops the subsystem from returning, and the condition that clears the gate. |
| `findings` | The register entries whose checks carry the gate (at least one, each once). |
| `status` | `open` or `cleared`. A gate clears only when every one of its `findings` is closed. |
| `cleared_by` | `null` while the gate is open; the item that cleared it once `cleared`. |
| `evidence` | Required once the status is `cleared`. |

No gate list exists in code yet: `backend/src/round_robin/research/gates.py` and `backend/src/round_robin/security/hosted_gates.py` are still to be written. The items that record the first gates add them, each with a test that the module's list of open gate IDs equals the register's open rows for its subsystem: x-research-retrieval-8 for research (D3), and x-app-config-security-1 for hosted mode (D4). From then on, the code that enables a subsystem refuses while its list is not empty and names the open gates, and every change that adds or clears a gate row updates the list in the same change.

`live_checks`: the live halves of findings, which only a live model, a real user or a real vendor can settle.

| Field | Meaning |
|---|---|
| `id` | `LC-<n>`. The `notes` of its finding name it. |
| `finding` | The register entry whose live half this is. |
| `what` | The part of the finding that no offline check settles. |
| `live_check` | The live probe or acceptance that settles it. |
| `settled_by` | The blocked-live item that runs it. |
| `status` | `requires-live-conformance` until it has run, then `passing` or `failed`. |
| `evidence` | Required once the status is `passing` or `failed`: the recorded live result. |

## Writing a strict check

- **Assert the corrected behaviour, never the defect.** Use `assert_corrected(condition, message)` from `audit_register` (backend) or `assertCorrected` from `frontend/tests/register/register.ts` (frontend) for the assertion that names the defect, in the test body itself (not in a fixture). While the defect exists that assertion raises `DefectStillPresent`, which is the only failure that counts as expected. Arrange-and-act steps use plain `assert` or `expect`: if the setup breaks, the test fails for real instead of hiding as an expected failure.
- **Mark it with the finding:** `@finding("<id>")` in pytest, or `registeredTest(import.meta.url, "<id>", "<title>", body)` in Vitest, called at the top level of the file. A legacy check keeps the same marker. Never add your own `xfail`, `skip` or `skipif`, never call `pytest.xfail()` or `pytest.skip()`, and in a file with registered frontend cases never use `describe`, `.skip`, `.only`, `.todo`, `.fails`, `skipIf`, `runIf`, `.concurrent` or `.sequential`: the register status decides how a check runs.
- **Port the audit's probe:** reproduce the failure scenario the probe recorded, so the check fails for the audit's stated reason. The probe sources stay in the kit; the entry links them.
- **Flipping changes no assertion.** When the fix lands, the same test passes. Change only the status, `closed_by` and, where useful, `evidence`. If the fix changes an interface the test uses, adapt the arrangement in the same change and keep every corrected-behaviour assertion at least as strong.
- **Class (a2) checks set `ROUND_ROBIN_REAL_MODEL_V0=1`.** IMPROVEMENT_PLAN §7.2 puts those interim patches behind that flag, so the check asserts the corrected behaviour with the flag on. Preflight freezes the flag into each run (`docs/adr/0002-the-real-model-flag-is-frozen-per-run.md`), and nothing reads the environment after that. A check therefore sets the flag before its run is seeded, and an adapter check builds its request the way `worker/tasks.py` `build_request` does, with `real_model_v0=True`.
- **Helpers from other test modules are allowed.** Moving or deleting such a module breaks collection, which fails the suite, so the register test must be updated in the same change. Shared arrangement lives in `backend/tests/register/register_support.py`.
- **Where the checks live.** Backend checks are in `backend/tests/register/`, grouped by area, with one module for each optional subsystem; those that replay the audit's probes on a Council-Quick meeting are in `backend/tests/council/test_replays_quick.py`, for the owner's attestations in `backend/tests/council/test_owner_attestations.py` and for its files and its models' limits in `backend/tests/council/test_capacity.py`. Frontend checks are in `frontend/tests/register/`. Every Vitest file there must load app source: `pnpm audit:full` runs Vitest with source coverage (`ROUND_ROBIN_SOURCE_COVERAGE=1`), and `frontend/tests/setup.ts` then fails any test file that instruments no app source.

## How the suite enforces it

`backend/tests/conftest.py` installs `backend/tests/audit_register.py` in every pytest run, including `uv run pytest -q`, which CI runs through `scripts/verify.py`.

The run stops with a usage error, before any test runs, when:

- the register breaks its structural rules: the entry fields and statuses, schema version 2, the closure mapping, ownership (`closed_by` an item key, equal to `item_key` unless a reassignment is noted), a closed entry that keeps a `live_check`, and the rows of the three sections (a row citing an unknown finding, a cleared gate without `cleared_by`, a live check its finding's `notes` do not name, and so on);
- a test names an unknown finding;
- a test claims an entry that links neither it as its `test` nor it as its `legacy_check` (so a third test cannot share one finding; a test whose path is not under the repository root, for example through a symlinked directory, is never linked: see `docs/adr/0001-register-links-need-a-computed-reference.md`), or one check is linked to two entries;
- a registered test or legacy check is missing or has lost its `@finding` marker (checked from the source, so it holds even when `-k`, `--lf` or a `::` selector narrows the run);
- a registered test or legacy check under a directory or whole-file argument of the run was not collected: a name outside pytest's file, class or function patterns, a conftest `collect_ignore` or an `--ignore`, or a module-level `pytest.skip` or `importorskip` (not checked under `--lf`, which skips whole files on purpose; to leave registered checks out of a run on purpose, select paths or node IDs, or use `-k` or `--deselect`);
- a registered test carries its own `xfail`, `skip` or `skipif` marker, including a module-level `pytestmark`;
- a test is linked to an entry whose status links no test;
- a registered test was collected but then dropped from the run without being deselected (`-k`, `-m`, `--deselect`, `--lf` and `--sw` deselect openly and are allowed).

A registered test then fails the run when:

- it is `expected-failure` or `requires-live-conformance`, or it is a legacy check, and passes (strict XPASS);
- it is `expected-failure` or `requires-live-conformance`, or it is a legacy check, and fails with anything other than a `DefectStillPresent` raised by a failing `assert_corrected` call in the test body: another error, a `DefectStillPresent` raised in a fixture or raised directly, or an imperative `pytest.xfail()`;
- it is the `test` of a `passing` or `superseded-by-redesign` entry and fails, calls `pytest.xfail()`, or passes without calling `assert_corrected`, or after catching a `DefectStillPresent` that one of its `assert_corrected` calls raised;
- it skips at run time;
- the run ends without a result for it (for example after `pytest.exit(returncode=0)` in another test).

CI runs the suite in one process. Under pytest-xdist each worker applies these rules to its own share: a usage error stops the run as an `INTERNALERROR`, and the check that every selected registered test produced a result is not made, because no single process sees every result.

`--runxfail` runs expected failures and legacy checks as plain tests, which shows each `DefectStillPresent` message. The run's summary prints two register lines before the short test summary: the entries by status, then the sections (milestones, gates and live checks, each by status) and the number of legacy checks.

`backend/tests/register/test_register_integrity.py` keeps the register complete. It checks:

- all 369 entries, once each, and the digest of the 362 audit IDs;
- the three history maps: every November-17 ID, every merged duplicate (with its own digest) and every November-27 item resolves;
- `fix_order` against IMPROVEMENT_PLAN §7.4;
- these status rules, including that every critical, high and open November-17 finding has an executable check, and that this document defines every status, field, section and deletion decision;
- that every linked pytest and Vitest check, and every legacy check, exists, and that every registered frontend file matches Vitest's `include` in `frontend/vitest.config.mts`;
- the milestones and live checks this version created, every entry's owner, and that section rows are never counted as findings, however many there are (a property test), and that a missing reference never matches a missing link, over every link shape (an exhaustive property test);
- that the binding fails closed in every case above, and still allows deliberate narrowing (`-k`, a node ID, `--deselect`, `--collect-only`, a whole-file argument, `--lf`). It runs a small separate pytest project for each case, including every rule of schema version 2: superseded entries and their legacy checks, the closure mapping, ownership and the three sections.

`backend/tests/register/test_closure_receipts.py` keeps the receipts honest (see [Closure receipts](#closure-receipts)). It checks that every closed entry in this register carries a valid receipt and that CI runs the receipt check with two commits checked out. In scratch git repositories it drives the real recorder and CI check: a green receipt followed by a source change fails; a receipt with a failed run, and a missing receipt, are refused; a clean run records exactly one receipt; only receipt files may be dirty; inputs that change during a run are refused; one commit with the fix, the flip and its receipt passes, and amending it outside the receipts directory fails; and the inputs hash leaves out the receipts directory and nothing else (a property test).

Frontend checks run under Vitest in `pnpm --filter @round-robin/web test`, which `pnpm audit:full` runs. `registeredTest` reads this register and applies the same semantics: a strict expected failure that passes fails, only a `DefectStillPresent` thrown by a failing `assertCorrected` counts as expected, a passing case must call `assertCorrected` with every call holding, and a case that is an entry's `legacy_check` runs as a strict expected failure whatever the entry's status. The binding's self-tests, at the end of `frontend/tests/register/live-workspace.test.tsx`, prove those rules, including through `registeredTest`'s own path (`defineRegistered`, which takes the register and Vitest's `test` as arguments) with a made-up register in which a legacy check that passes fails its case. Vitest has no expected-failure outcome, so it reports a registered expected failure as a passed case; the register's statuses, not Vitest's counts, say which cases are expected failures. Python cannot watch a Vitest run, so the frontend rules that `test_register_integrity.py` applies (`frontend_test_defined` in `backend/tests/audit_register.py`) are read from the source text: they cannot see a case written inside a block that never runs, and a reviewer checks registered frontend files for that.
