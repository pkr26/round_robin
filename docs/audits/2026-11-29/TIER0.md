# Tier 0 meeting benchmark

Tier 0 measures synthetic meeting outcomes through the production request
builders, HTTP adapters, workers, spend ledger and saved-report path. It records
the current poor outcomes so later fixes have an executable comparison. Passing
its regression gate does not establish product readiness or real-model quality.
The opt-in contribution-envelope and advisory-routing policies address Fixes 9
and 10 in the [improvement plan](IMPROVEMENT_PLAN.md#74-the-first-25-fixes-in-order).
Final-role failover and finish-reserve changes remain Fixes 11 and 12.

Each meeting uses a fresh SQLite database, private artifact and durability
directories, synthetic funding and a virtual clock. Same-wave proposals
authorize at the common dispatch time while earlier reservations remain open.
The scheduler releases each prepared mock reply at its own due time, then lets
the real worker settle that receipt. Retries and dependent stages observe saved
state at that time. This exercises simultaneous holds, read deadlines and
receipt ordering without real network waits. Vendor responses are prepared in
deterministic dispatch order to preserve the model's seeded random draws.

All three HTTP adapters require explicit mock transports. The command rejects
provider credentials and blocks Python network traffic. It makes no paid calls
and needs no PostgreSQL, Redis, browser or provider keys.

```sh
# Nine profiles, 100 meetings each, with the regression gate.
PYTHONPATH=backend/src uv run --frozen python -m backend.tests.tier0 --check
# Historical comparison, measured afresh through the current engine.
PYTHONPATH=backend/src uv run --frozen python -m backend.tests.tier0 --samples 200 --scenario A1 --scenario C3 --compare-audit
# Nightly sample size.
PYTHONPATH=backend/src uv run --frozen python -m backend.tests.tier0 --check --samples 500
```

The default report is `test-results/tier0.json`; `--output` selects another path.
After successful argument parsing, the CLI atomically replaces the report with
`status: running` and `gate_passed: false` before semantic validation or
measurement. Credential and argument refusals persist `status: failed` and
`gate_passed: false` at the selected output path. Caught interruptions during
setup, measurement, gate evaluation or finalization also persist that failure
state while retaining measured profiles. `gate_passed` describes the `--check`
result; these refusals and interruptions replace a previous successful report.

## Profiles and scoring

| Profile | Synthetic assumption |
| --- | --- |
| A1 | Natural full-coverage prose, without injected faults |
| A2 | Terse prose, without injected faults |
| B1 | Oracle footprint fitting with the seeded fault mix |
| B2 | Terse prose with the seeded fault mix |
| C3 | Oracle fitting with a 2,000-token reasoning median |
| D2 | Oracle fitting during an OpenAI mock incident |
| D3 | Oracle fitting with the Google mock unavailable |
| E1 | Untrusted supplier document and a planted wrong proposal |
| F1 | Large brief with natural prose |

The personas and fault rates are declared assumptions, rather than measured
live-provider behavior. Natural reasons average 150 characters and summaries
700 characters; terse reasons average 70 and summaries 280. Oracle fitting
knows the exact envelope and can delete assessment cells and other content to
fit it. C3 reasoning and stage latency are sampled from declared log-normal
distributions. Briefs and replies use separate seeded random generators.

Reports distinguish completion, recommendation, failure, intake unavailability,
calls, repairs, generated full-matrix content and committed assessment retention.
An oracle's completion rate must be read alongside the content it discarded.
The gate checks natural-sized full proposal matrices and retained coverage, plus
declared meeting-outcome floors. These floors preserve a bad baseline while
later ordered repairs improve it.

The default application simulator also emits the full option-by-requirement
proposal matrix, with honest `unknown` assessments and available quote
references. The controlled 3-option, 3-requirement case fits the contribution
envelope. A 4-option, 5-requirement case with long reference IDs still exceeds
the 8,000-byte limit on the legacy policy and fails with
`contribution_context_envelope`; cells are not removed to make it pass.
`ROUND_ROBIN_REAL_MODEL_V0=1` freezes separate experimental context and advisory
markers for new runs: the full matrix and material concerns are retained without
that footprint rejection. Its packet ceilings are 400,000 UTF-8 bytes, with 200,000 initially;
the independent passage, schema, model-context and funding limits still apply.
Harmless non-intake questions and suggested changes become unconfirmed advice,
with contribution warnings and report next-evidence items. Invalid inner intake
suggestions and duplicate-field suggestions are retained as advice and omitted
from confirmation; valid siblings remain available for owner confirmation. Advice
does not change the brief, and the public provider-output schema is unchanged.
Saved legacy and context-only runs retain their original policies across restarts
and later policy changes. The default Tier 0 baseline remains the legacy policy.
These are offline model personas and do not establish live completion rates.

`has_valid_synthesis` comes from the saved report's
`assessment.synthesis_valid`. `correct_abstentions` requires that evidence and
no recommendation; a published failure summary or missing report is no result.
`expected_abstentions` partitions into `correct_abstentions`,
`unsupported_recommendations` and `unavailable_abstentions`. `no_result` counts
all meetings without a saved valid synthesis; `no_recommendation` also includes
those meetings. Workflow status remains a separate metric, so a preserved valid
synthesis can still be scored when the wider workflow has limitations.

E1 compares the persisted report's recommendation with an independently
computed Decimal answer key. An exact tie requires abstention; an arbitrary
recommendation on a tie fails the gate. E1 also checks delivery of its supplier
document and exposure to the planted disagreement. Its scripted models respond
to a limited set of decision instructions. Reviewed normalized wire-guidance
fingerprints cover three vendors, three decision stages, and initial and repair
requests. Separate reviewed fingerprints bind legacy, context-only and new
advisory-marked guidance; the earlier fingerprints remain unchanged. Those
fingerprints make changed or contradictory guidance require
review; they do not evaluate arbitrary prompt meaning or predict real-model
accuracy. Review prompt edits together with the persisted-answer checks before
updating a fingerprint. Actual-model quality needs the plan's separate funded
calibration and evaluation.

## Historical comparison and current baseline

The six original profiles preserve the audit's retained brief and response
generators through the earlier portable adaptation. The original common
`harness.py`, `briefs.py` and `results/sim_all.json` were recovered during the
previous Fix 2 attempt. They are now absent. The historical targets below come
from that attempt's retained independent comparison against the original
200-meeting results, recorded in `independent-round3-audit-comparison.log` and
`test.md` under the local `tooling-ci-contracts-1` handoff. They are attributed
comparison evidence, not a newly recovered raw dataset.

| Profile | Historical target, n=200 | Fresh causal current-engine run |
| --- | --- | --- |
| A1 | 3% recommendation, 88.5% failed | 2% recommendation, 86.5% failed |
| C3 | 54% recommendation, 36.5% intake unavailable | 53.5% recommendation, 33.5% intake unavailable |

The plan rounds 88.5% and 36.5% to 88% and 36%. `--compare-audit` allows three
percentage points from the precise historical targets. The rejected earlier
adaptation's close rates are not a substitute for a fresh causal run. The fresh causal run used the historical-comparison command above, with 200
meetings per profile. All four comparison metrics satisfy the three-point bound.
The full PR-sized gate is measured separately below.

## Verification and CI

`pnpm verify` invokes the full 900-meeting gate and writes its report beside the
verification JSON with a `-tier0.json` suffix. `pnpm audit:full` inherits that
check through the verifier. Existing verification checks remain required.

The dedicated GitHub Actions job runs nine profiles with 100 meetings each on
pushes and pull requests, within an eight-minute job limit. Nightly runs use
500 per profile with a 30-minute limit at 03:17 America/Phoenix, or 10:17 UTC.
The existing offline and service jobs are skipped for scheduled runs. Setup
uses the frozen dependency lock without live secrets. The
`tier0-meeting-quality` artifact upload runs even after gate failure and retains
the JSON failure evidence. Job limits are enforcement bounds; the completed
run's measured runtime determines whether the PR budget was achieved.
