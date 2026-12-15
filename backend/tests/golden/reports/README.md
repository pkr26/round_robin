# Golden historical reports

Saved reports must stay readable, and render exactly as they did, whatever later changes to the decision rules or the
code (the audit's fix #17: exports-read-adapters-3 with persistence-schema-5; IMPROVEMENT_PLAN 7.4 and risk 9;
[ADR 0012](../../../../docs/adr/0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md)). This folder holds
reports saved by earlier code as CI fixtures that every run of the suite reads.

## What is here

- `databases/*.json`: three small deployments, every row of every table, written by `build_golden_reports.py` from
  meetings that the code of x-exports-read-adapters-3 ran and published, offline (the deterministic simulator and
  scripted live advisers):
  - `status-quo-follow-up`: a simulated meeting whose cheapest option is the status quo, and its linked follow-up with a
    larger budget, whose report compares itself with its parent's;
  - `objections`: a simulated meeting with an obligation journal: a material objection that the synthesis and the audit
    only answer, and adviser dissent;
  - `attested-live`: a live meeting with scripted advisers, then an owner who records every attestation the assessments
    route accepts (report versions 1 to 3).
  Their seals were made with `GOLDEN_KEY` (`golden_support.py`), which the tests set as the deployment's key.
- `expected/<case>/<run>/`: what an owner reads of each saved report, pinned when the databases were built: every
  version's report body (`report-v<n>.json`, the exact bytes `GET /api/runs/{id}/reports/{n}` returns), and the latest
  version's JSON and Markdown exports (exact bytes) and the text of its PDF export (a PDF also embeds the moment it was
  made, so its text is compared).
- `evidence-2026-11-16/`: byte copies of the five reports saved on 2026-11-16 in
  `docs/evidence/code-review-second-pass-2026-11-16/evidence/`, with `MANIFEST.json` holding the digest that folder's
  `evidence-index.json` recorded for each. They are copies so that archiving docs/evidence cannot break them. They are
  bare report documents (built from stand-in steps, never stored rows), so they are read with the report schema's read
  validation and rendered by the export renderer, and their renders are pinned in `expected/evidence-2026-11-16/`.

## What the tests require (`test_golden_reports.py`)

Under each of the audit kit's rule changes (`golden_support.policy_drift`: a stricter readiness rule, from
`probe_11_policy_coupling.py`; an extra objection opening with adviser dissent made material, from
`probe_policy_drift.py` scenario B and claims-discussion-5; the status quo as a baseline, from `probe_policy_drift.py`
scenario A and e2e-dynamic-run-2), one at a time and all together, and without any:

- every saved report reads through the report, version, snapshot, run and calculation routes, and renders exactly as
  pinned (report bodies and JSON and Markdown exports byte for byte, PDFs by their text);
- the owner can still attest a golden report: the attestation succeeds and its new version reads back, while the earlier
  versions read exactly as before;
- a new follow-up of the golden parent keeps its comparison: its report names the parent's report and never says the
  prior report is unavailable;
- the 2026-11-16 copies still hold their recorded bytes, validate, and render as pinned;
- a golden database saved before reports were sealed (no seals, no digests in its journal) is sealed once by the
  migration's backfill and then reads and renders exactly as pinned.

At the parent of x-exports-read-adapters-3 every case under a rule change failed, as the audit describes.

## Rebuilding

The fixtures are history: a test that stops matching them is a regression to fix, not a reason to rebuild. Add a fixture
only deliberately, by extending `build_golden_reports.py` (its reviewer reviews the script, not the data), then:

```sh
uv run python backend/tests/golden/reports/build_golden_reports.py
```

It refuses to run with provider credentials in the environment, makes no provider call, and rewrites every file here.
A schema change that adds a column keeps loading these rows (the column takes its default); one that renames or removes a
column must update `golden_support.load` in the same change, and the renders must still match.
