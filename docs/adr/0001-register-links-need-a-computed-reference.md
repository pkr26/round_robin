# ADR 0001: The register binding links a check only through a computed reference

- Status: accepted, 2026-12-13 (work item x-audit-history-trajectory-4-protocol)
- Scope: the findings register's test bindings, `backend/tests/audit_register.py` (pytest) and `frontend/tests/register/register.ts` (Vitest); the rules are in `docs/audits/2026-11-29/REGISTER.md`

## Context

The pytest binding links each collected `@finding` test to its register entry by comparing the test's reference (its root-relative `path::selector`) with the entry's two links, `test` and `legacy_check`. The binding computes no reference (`None`) for an item whose path is not under the repository root, for example a test reached through a symlinked directory. An unset link is `null`, which is also `None`.

The same defect has now occurred twice. IMPROVEMENT_PLAN §7.1 asks for a property test and a one-page ADR on a second occurrence of a defect class.

1. At 47f1c5e (the register as item 1 committed it), a `requires-live-conformance` entry with no offline check (`test` null) accepted a `@finding` test from outside the root and ran it as the entry's strict expected failure, so the run passed. The claim check `entry["test"] != reference` compared `None` with `None`.
2. Round 1 of x-audit-history-trajectory-4-protocol widened it to every entry without a legacy check. The claim check became `reference not in (test, legacy_check)`, and the test then ran as that entry's legacy check. The independent reviewer found this.

In both cases the binding failed open: a check the register does not link could count as a finding's expected failure, and a third test could share a finding.

## Decision

- A check is linked only when a computed reference equals a link that is set. `link_role(entry, reference)` returns `"test"`, `"legacy"` or `None`. It returns `None` whenever the reference is `None` or the matching link is `null`, and either guard alone is enough.
- The collection hook stops the run for every `@finding` test without a role. The message names the test's node ID, and, when the test has no reference, says that its path is not under the register's root.
- The Vitest helper's `registeredRole` applies the same rule. Its references are always computed from the module URL, and a `null` link never matches.
- A test that claims a finding must live under the repository root. A plain test outside the root still runs normally.

## Consequences

- `backend/tests/register/test_register_integrity.py` proves the rule in three ways:
  - `test_a_test_outside_the_root_is_never_linked` covers four entry shapes, each run as its own small pytest project;
  - `test_a_missing_reference_never_matches_a_missing_link` checks every link shape exhaustively;
  - `test_a_test_outside_the_root_runs_normally_when_it_claims_no_finding` shows that the rule refuses only tests that claim a finding.
- A new kind of link (a third role, say) goes through `link_role` and extends the property test.
