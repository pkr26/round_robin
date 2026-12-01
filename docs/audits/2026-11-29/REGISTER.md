# Audit findings register

The [register](register.json) tracks the 329 November 29 findings, 33 gap-round
entries and seven distinct open November 17 findings. The `historical_findings`
map resolves all 12 archived IDs. Three point to equivalent November 29 findings,
and two have tests documenting their earlier closure. Keep those IDs when
updating entries so earlier evidence remains discoverable.

When a verifier corrects an original claim, retain its stable ID and track the
corrected description. Keep the original title and correction provenance with
the entry so its history and executable acceptance criterion remain clear.

The audit moratorium remains in effect until the Phase 4 results. When a future
audit is authorized, start with this register. Retain canonical and historical
IDs, attach repeated observations to the existing entry, and record dispositions
with linked evidence. Add a new ID for each distinct finding.

| Verification status | Meaning |
| --- | --- |
| `expected-failure` | The linked offline test reproduces the defect and fails strictly if it unexpectedly passes. |
| `passing` | The linked test asserts corrected behavior and runs as an ordinary passing test. |
| `needs-port` | The source kit contains an executable artifact that has yet to be ported as a behavioral test. |
| `needs-reproduction` | Reproduce the finding on the current code and record the result before making a fix. |
| `requires-live-conformance` | Service behavior requires approval for a capped live calibration run, then a sanitized cassette for offline replay. |
| `evidence-upgrade` | The audit explicitly identifies this as additional service evidence for the linked canonical findings. Those findings retain the executable checks and disposition. |
| `not-reproducible`, `superseded-by-redesign`, `removed-with-subsystem` | Keep the ID and use `evidence` to link a repository file resolving inside `docs/audits/` documenting the independent disposition. |

`source_probe` points to a source artifact relative to the ignored
`.local/audit-2026-11-29/` kit, or to the tracked November 17 archive when
the path begins with `docs/`. The kit's original finding ID locates the full
evidence and any additional probes.
Current tests run with `uv run pytest -q` or `pnpm --filter @round-robin/web test`.
Python expected failures use `strict=True` and verify that the declared assertion
was raised by the test body for the exact case ID. A registered passing test
uses the `audit_case` marker and executes as an ordinary test. Frontend cases
record the observed behavior for their case ID only after setup and control
assertions pass. CI requires that evidence in the current Vitest results. A
passing case must have a failure-free execution record; errors retained from a
failed retry cannot certify an observation. A finding with distinct reproduction
paths can track additional cases in
`checks`, each with its own ID and status.

The inventory tracks outstanding ports and reproductions alongside executable
checks. Confirmed findings require a check, disposition or an explicit evidence
link. The only outstanding port is Fix #7, skipped by the owner. Unverified lows
remain pending reproduction. The product-value finding also retains a separate
gate for approved provider comparisons and consented owner sessions.
To port a probe, assert the desired behavior and reproduce the specific
defect in the portable test. Keep setup errors visible. When the defect is
fixed, switch the entry to `passing` and run both independent gates on the
resulting patch. Keep production keys, raw probe evidence and real briefs outside
the repository. Live checks need approval for the specific run and its spend cap.
