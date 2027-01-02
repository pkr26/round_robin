# Round Robin

Compare two to four small-business project approaches or supplier offers against budget, deadline and practical constraints. Keep the evidence, calculations, alternatives, disagreement and next action inspectable.

The November 17 [algorithm repair record](docs/evidence/algorithm-fixes-2026-11-17/IMPLEMENTATION.txt) documents the current discussion changes: signed claim premises, persistent objections, scoped owner attestations, bounded context and retrieval, durable retry timing, shared protocol decisions, visual edit/regression records and stronger paired evaluation tooling. Existing saved reports retain their original versions. Earlier audits describe their recorded source snapshots; their coverage percentages do not certify this revised source. Real-provider quality and human acceptance remain separate evaluation work.

**Status:** the durable local application includes provider, worker, evidence, export, recovery and security layers, bounded correction/re-audit, immutable claim versions with explicit parent-evidence reuse, and atomic replacement of an active parent run. The [fresh exhaustive audit](docs/evidence/exhaustive-audit/REPORT.md) records new source reviews, adversarial tests, repairs and coverage evidence. Optional visual/native capabilities remain explicitly gated. The default local experience uses **simulated advisers** and makes no paid requests. Real-user studies, funded provider evaluations and hosted/visual release acceptance remain pending.

On November 16, 2026, the user authorized construction through the remaining phases before resolving external blockers. This supersedes earlier construction-order dependencies; it does not establish a passed research or release gate. See the [implementation record](docs/evidence/implementation-phases.md) and the [remaining acceptance work](docs/ACCEPTANCE_BLOCKERS.md).

## Run locally

Requirements: Node.js 24, pnpm 9.15.9, [uv](https://docs.astral.sh/uv/), and a running local Docker daemon. On this Mac, `colima start` starts the available daemon.

```sh
uv sync --frozen
pnpm install --frozen-lockfile
pnpm dev
```

Open **http://127.0.0.1:3000/live**. The supervisor starts PostgreSQL and Redis, applies migrations, then launches FastAPI, Celery workers, the dispatcher/reconciler and Next.js. It explicitly selects simulated execution and disables paid access. Ctrl+C stops its owned app processes; database volumes preserve saved comparisons.

- `/` is the fictional sample, available without inference.
- `/live` is the connected workspace: save/autosave drafts, review preflight, start a simulation, reopen results, inspect evidence/calculations, create linked follow-ups, export, and record choices/outcomes.
- `/design` is the optional visual workspace; the visual gate is closed until explicitly configured.
- The API runs at `http://127.0.0.1:8000`; `/docs` describes its typed routes.

`pnpm dev:web` starts only the frontend. Settings use environment variables; [.env.example](.env.example) documents the local defaults. No provider keys are required for simulation. See the [operator runbook](docs/OPERATIONS.md) for explicit live configuration, hosted identity, backups, recovery and native rendering.

## What is built

- Durable owner-scoped meetings, revision-checked drafts, immutable brief/report history, command UUID tombstones, expiring single-use preflight/Start, clarification and linked follow-ups.
- Independent proposals, synthesis, a distinct audit and bounded correction/re-audit within the original allowance, with configured HTTP provider adapters, bounded retries, active deadlines, cancellation fences, queue recovery and ordered event replay.
- A shared conservative spending ledger with run/owner/deployment ceilings, unresolved-exposure carryover, kill switch, and reserved finishing money/calls/time. Keys alone never authorize spending.
- Canonical selected UTF-8 evidence, scope/hash checks, immutable claim versions, explicit parent-evidence selection and freshness downgrade, Decimal calculations, application-derived readiness, approved public-term search and DNS-pinned bounded retrieval. Missing or unchecked evidence stays explicit.
- JSON, Markdown and visually checked PDF exports from the same saved report version. Export retries do not call models.
- Authlib OIDC/invitations, opaque sessions, CSRF/expiry/revocation, private artifact access, retention cleanup, operator commands, coherent backups and quarantined synthetic restore.
- Gated raster versions, pixel-bound review contracts, bounded image jobs and native-source rendering. Actual provider/image quality and improvement need their own funded evaluation.
- The first parts of the Council, the redesigned meeting engine: the Frame a meeting decides, the Board of its advisers' final positions and verdicts, and board-decision-v2, the computed, evidence-gated vote that will give the Council's answer ([ADR 0024](docs/adr/0024-the-councils-answer-is-a-computed-evidence-gated-vote.md)); and the evidence pack of passages the advisers will quote, each with a handle, a trust tier and the party it belongs to, if any, the verifier of their quotes, and the conversion of today's briefs into a Frame ([ADR 0025](docs/adr/0025-evidence-is-quoted-verbatim-from-a-pack-of-party-bound-items.md)); and the advisers' per-stage output contracts with their salvage, repair diagnostics and opening packet ([ADR 0026](docs/adr/0026-each-stage-answers-a-static-pinned-contract-and-salvage-keeps-what-it-can.md)); and scripted advisers that write those contracts' answers offline, among them adversarial personas, with an adapter for the worker's adapter registry ([ADR 0027](docs/adr/0027-scripted-seats-write-the-councils-answers-offline-behind-the-workers-adapter-interface.md)); and the Council's tables, in which the database refuses, among other rows, a lean outside 0 to 1 and a verdict on an option or criterion outside its run's frame, with the registry of immutable, hashed protocol specs that a council run is to pin, starting with council-quick-v1 ([ADR 0028](docs/adr/0028-each-council-run-pins-an-immutable-protocol-spec-and-council-state-lives-in-constrained-tables.md)); and Council-Quick, the first council meeting that runs, behind `ROUND_ROBIN_COUNCIL=1`: three sealed openings, by the simulated advisers in a simulated meeting or the configured HTTP adapters in a live one, and a decision computed and published from them, with minutes that a clerk chooses from the record's own sentences ([ADR 0029](docs/adr/0029-council-quick-is-the-first-runnable-council.md), [ADR 0030](docs/adr/0030-a-council-decision-is-a-hashed-record-and-its-clerk-chooses-what-the-owner-reads-first.md)); and the owner's attestations on a finished council meeting, each of which decides its cell and has the decision computed again ([ADR 0031](docs/adr/0031-the-owners-attestation-decides-its-cell-and-the-decision-is-computed-again.md)); and the files a council meeting reads, and the one rule by which its preflight, its worker and the vendors' adapters judge whether a call fits its model ([ADR 0032](docs/adr/0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md)).

## Verify

Every audit and every fix starts from the [findings register](docs/audits/2026-11-29/REGISTER.md):
one entry per finding, each with a stable ID and a verification status. Critical,
high and open November-17 findings have executable checks that `uv run pytest -q`
and the frontend tests run; every other entry gains its check when the work item
that owns it ports the audit's probe. A finding is never dropped between cycles,
and it closes only with proof: a passing check of the corrected behaviour, or
recorded evidence that the defect no longer reproduces or that its code was deleted.
A finding that the redesign replaces closes on the new path's test, while its old
check keeps proving the legacy code still has the defect until that code is deleted.
Every closure carries a receipt that `scripts/record_closure.py` writes only after
running the closing check itself, bound to a hash of exactly the inputs it ran on;
CI compares that hash with the commit that closes the entry.
The register also names the work item that owns each finding, and tracks the
programme's milestones, the re-enable gates for public web research and hosted
mode, and the live checks that only real models or real users can settle.
Meeting outcomes are measured by the [Tier 0 benchmark](backend/tests/tier0/README.md),
which `pnpm verify`, `pnpm audit:full` and CI run: synthetic meetings with
realistic fake models (natural-length, provider-shaped answers from advisers that
follow the instructions they are actually sent) go through the production request
builders, HTTP adapters, worker, ledger and saved report, each with an answer key,
and `--check` fails when completion, recommendation or decision-quality rates
leave the recorded baseline, when a meeting crashes, when the instruction text
sent to the advisers changes in any words, or when a chaos scenario lets a fault
in one meeting stop an unrelated one. That baseline records today's poor outcomes:
for example, naturally verbose advisers get a recommendation in about 4% of
meetings (the 2026-11-29 audit measured 3%).
Decisions themselves are scored by [DecisionBench](docs/adr/0023-decisions-are-scored-against-answer-keys.md)
(`evals/`): the 2026-11-29 audit's 40 golden briefs, each with an answer key, run
through the legacy pipeline with every adviser right, with a wrong synthesizer
that the auditor either endorses or rejects, and in the default simulation, and
are scored for decision accuracy against the keys, repeat-decision agreement
across seeds, and the audit's readiness and narrative checks. `pnpm verify`,
`pnpm audit:full` and CI's Tier 0 job run `evals/tests`, which fails when a fresh
run differs from the newest `legacy-*.md` file in `evals/golden/results/`, in its
outcomes or in its text, which the code renders again from the run, or differs from
the audit's run in a case that is not tied to the fix that changed it. `uv run python
-m evals.golden.council_arm` runs the briefs through Council-Quick meetings with one
wrong adviser, and decides each again once a truthful owner has attested; its recorded
results gate nothing yet.
Earlier audits remain historical records, including the [exhaustive audit](docs/evidence/exhaustive-audit/REPORT.md)
with its independent domain reviews and cross-reviews, adversarial regressions,
actual service/browser/native checks, dependency scans and strict coverage
evidence. Engineering verification does not establish complete phase or release
acceptance.

The native renderer image was reduced to its required Chromium runtime and
rescanned. Its remaining upstream OS advisories have no vendor fixes and are
tracked as open in the audit report; passing tests and coverage do not clear
those advisories for public release.

```sh
pnpm exec playwright install chromium   # once
pnpm contracts                         # regenerate authoritative browser contracts
pnpm verify                            # offline unit/fault/contracts/build + sample browser checks
pnpm verify --services                 # stop dev first; isolated actual-service + connected browser checks
pnpm audit:full                        # all profiles + source-bound coverage; build native image first
```

The service profile requires a loopback PostgreSQL database named `round_robin_test` and Redis database 14. Create the test database once when using the supplied Compose stack:

```sh
docker compose exec -T postgres createdb -U round_robin round_robin_test
```

The verifier creates and removes its own schema; process tests use disposable resources. It refuses production targets. Default tests reject provider credentials and external Python socket traffic; browser tests reject non-loopback requests. No paid requests run in CI. These application guards are distinct from operating-system isolation for arbitrary executables.

Native sandbox checks are a separate explicit profile after building the renderer image described in the runbook. A broker outage/restart check can additionally create and stop its own disposable Redis container:

```sh
pnpm verify --services --native
ROUND_ROBIN_TEST_DOCKER_FAULTS=1 pnpm verify --services --native
```

`pnpm audit:full` requires **strictly more than 95% line and branch coverage in
each of 22 service/package groups**, including frontend, native renderer,
migrations, operational tooling, DecisionBench (`evals/`) and the Council's
`domain/`, `deliberation/` and `decision/` packages. It captures original TypeScript/TSX and
JavaScript source, checks all executable files are represented, and binds the
results to hashes of source, tests, configuration and dependency locks. A fresh
output directory is required; changed inputs or incomplete final records fail
the gate. See the [operator runbook](docs/OPERATIONS.md) for the image build and
audit commands.

Standalone verifier commands save results to `.local/evidence/implementation-checks.json` by default. The full audit creates an isolated timestamped directory, or accepts `--output <new-directory>`. Checked-in current results are linked from the [fresh audit report](docs/evidence/exhaustive-audit/REPORT.md); the [implementation evidence](docs/evidence/implementation-phases.md) retains earlier construction history. CI configuration exists in [.github/workflows/verification.yml](.github/workflows/verification.yml); local results do not claim a hosted CI run.

Useful checks and tools:

```sh
uv run pytest -q
uv run python -m backend.tests.tier0 --check --samples 100   # Tier 0 meeting benchmark
uv run python -m evals.golden --check                        # DecisionBench: golden briefs against their answer keys
uv run python scripts/record_closure.py check                # every register closure in HEAD is bound to its run
pnpm contracts:check
uv run python scripts/scenario_summary.py --check
uv run python -m experiments.evaluation validate
PYTHONPATH=backend/src uv run python -m round_robin.ops config-check
```

## Plans and remaining acceptance

| Document | Purpose |
| --- | --- |
| [Findings register](docs/audits/2026-11-29/REGISTER.md) | Every audit finding, its verification status and, once ported, its executable check |
| [Product plan](docs/PROJECT_PLAN.md) | Audience, scope and prospective scorecard |
| [Implementation blueprint](docs/IMPLEMENTATION_BLUEPRINT.md) | Data, authorization, privacy, budget and operational contracts |
| [Implementation phases](docs/IMPLEMENTATION_PHASES.md) | Phase evidence and release gates |
| [Failure handling](docs/FAILURE_HANDLING.md) | Exact 100 scenario obligations and combined failures |
| [Delivery backlog](docs/DELIVERY_BACKLOG.md) | Work order and acceptance evidence |
| [Visual workflow](docs/VISUAL_DESIGN_WORKFLOW.md) | Gated image review/improvement and native output |
| [Research protocol](docs/RESEARCH_PROTOCOL.md) | Consented real-user observations and study preparation |
| [Evaluation tooling](experiments/README.md) | Frozen identities, repeats, blind grades and conservative measurement |

The external acceptance work remains: five-user discovery/comprehension, an explicitly funded three-arm provider comparison, fresh 48-task end-to-end human evaluation, actual-provider speed/cost measurements, full manual accessibility review, hosted staging, and visual demand/quality studies. Tests and model agreement do not establish real-world correctness. No users were contacted, no paid providers were invoked, and no deployment was performed during implementation.
