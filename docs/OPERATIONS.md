# Round Robin operator runbook

Run the local product in simulated mode first. Live text, search, image and vision requests require separate operator funding configuration and an explicit user Start. This runbook describes implemented commands; it does not establish the human evaluation, live-provider quality, hosted staging or release gates in the [phase plan](IMPLEMENTATION_PHASES.md).

## Start the local workspace

Use Python 3.12, `uv`, pnpm and a running Docker daemon with Compose. From the repository root:

```sh
uv sync --locked
pnpm install --frozen-lockfile
pnpm dev
```

The supervisor starts this project's PostgreSQL and Redis services, applies Alembic migrations, checks configuration, then launches the API, Celery workers, dispatcher and web application. Open `http://127.0.0.1:3000/live` for saved comparisons or `http://127.0.0.1:3000` for the fictional walkthrough. The supervisor explicitly sets development identity, simulated execution and paid access off. It does not load a private `.env` file automatically.

Ctrl+C stops the supervisor's application processes. PostgreSQL volumes and saved comparisons remain. `docker compose stop postgres redis` stops this project's services without deleting their data. Existing processes on ports 3000 or 8000 must be stopped before starting another supervisor.

Once startup succeeds, an unexpected text-worker exit restarts that worker
after delays of 1, 2, 4, 8, 16 and then at most 30 seconds. A minute of worker
uptime resets the delay. Its old process group is cleaned before replacement;
the API, dispatcher and web process keep running. Their own exits, an initial
startup failure or an inability to launch a replacement still stop the workspace.
Ctrl+C or SIGTERM cancels a pending replacement and closes the owned processes.
Startup has a fifteen-second deadline and verifies the invocation's exact worker
identity through `/ready` before advertising the workspace.

```sh
uv run python scripts/dev.py --check
uv run python scripts/dev.py --skip-services
```

`--check` verifies services and migrations without launching the application processes. `--skip-services` uses the operator's already configured PostgreSQL and Redis. All supervisor modes first reject non-loopback database/broker targets and connection-query routing overrides, before starting services or running a migration. An inherited remote URL is not a development target; use explicit loopback services. This check does not turn an arbitrary local database into disposable test data.

| Configuration | Local default or behavior |
| --- | --- |
| `ROUND_ROBIN_DATABASE_URL` | The Compose PostgreSQL service on loopback port 55432; credentials are defined in `compose.yaml` |
| `ROUND_ROBIN_BROKER_URL` | Set by the supervisor to `redis://127.0.0.1:56379/0` |
| `ROUND_ROBIN_ARTIFACT_DIRECTORY` | `.local/artifacts`; keep it private to the operator account |
| `ROUND_ROBIN_ENV` | `development`; the identity is accepted only over loopback with allowed Host/Origin and no external proxy headers |
| `ROUND_ROBIN_EXECUTION_MODE` | `simulated` |
| `ROUND_ROBIN_PAID_ACCESS` | `0` |
| `ROUND_ROBIN_TASK_QUEUE` | `round_robin`; verification uses a separate generated queue |
| `ROUND_ROBIN_WORKER_READY_DESTINATION` | The supervisor assigns its own unique Celery hostname; separately supervised services can optionally name the expected core worker |

The saved sample remains fictional. Simulated runs process the user's actual saved brief through simulated adapters and retain that label in their reports. Saving or correcting a draft, preflight, reading evidence and exporting an existing report require no inference.

## Operator commands and service lifecycle

Run these from the repository root with the same database, artifact and funding environment as the service:

```sh
export PYTHONPATH="$PWD/backend/src"
uv run python -m round_robin.ops config-check
uv run python -m round_robin.ops usage-inspect
uv run python -m round_robin.ops purge-inspect
```

`config-check` validates the configured profile and actual migration head without calling providers. `/health` reports process/configuration state; `/ready` also checks database/schema compatibility and restoration quarantine. PostgreSQL stacks additionally require a fresh response from an active core consumer of the configured task queue, and the configured destination when supplied. An image-only or unrelated worker cannot satisfy that proof. SQLite factories used by offline tests and synthetic restoration retain database-only readiness. A configured funding flag does not prove a provider connection or override policy locks.

Core consumers retry broker connections indefinitely, including startup and
mid-run reconnects. Publishing retains finite, nonretrying behavior, with work
intentions preserved in PostgreSQL for reconciliation. A broker outage does not
renew an active deadline, authorize another paid request or release an uncertain
charge. A long outage can still exhaust a meeting's existing allowance.

The worker proof uses a short owned probe process, a nonretrying control message
and an atomic two-second Redis receipt. It creates no reply queue or paid task.
The API bounds the probe and cleanup, reaps its process, and admits only one probe
at a time. A failed or concurrent proof returns a fixed unavailable reason;
existing storage/quarantine reasons retain priority. This health failure does not
set a durability gate or spending lock. See [Worker recovery](WORKER_RECOVERY_ADR.md).

```sh
uv run python -m round_robin.ops drain
uv run python -m round_robin.ops drain --off
uv run python -m round_robin.ops spend-lock
```

Drain pauses new admission while admitted work can finish within its original limits. The spend lock blocks new paid authorizations; requests authorized before the lock or cancellation can still finish and incur charges. Unknown exposure remains counted. `drain --off` does not clear restoration quarantine or unlock spending.

For an upgrade, drain, wait for admitted work to settle, stop application processes, take a private backup, apply `uv run alembic upgrade head`, then restart compatible API/workers/dispatcher and check `/ready`. Run migrations before workers. Apply `4e94fd63d25a` against the database with the same `ROUND_ROBIN_COMMAND_HASH_KEY` used by the API and workers. The migration authenticates historical report and contribution identities, each run's event boundary, and its last historical report version. It also records keyed hashes of the saved content present at upgrade. Historical reads verify that content and use frozen validation rules. For a stopped run with a saved report, owner attestations create a new version from its verified discussion. New publications and contributions carry a SHA-256 digest and a keyed authentication code bound to their run and journal entry.

Use the online migration for an existing installation. Generated offline SQL provisions an empty database. Keep the command hash key in private configuration across restarts and restores. A different key makes authenticated records unreadable. Keep the key apart from database backups. Backups include claim versions and reuse records, which whole-meeting deletion purges with their linked content. Restore verification requires the complete table inventory and matching schema revision. Preserve the compatible restore toolchain and original snapshot during an upgrade. A binary rollback must retain compatible database/accounting/deletion history; do not rewind the database or replay paid commands to make an old binary appear compatible.

Discussion policies have registered executable versions. New preflights pin the current registered version and a digest covering shared policy settings and the selected profile. Queued, running and awaiting-input runs retain their original registered implementation across a default-version change. Historical `bounded-independent-review-v2` identities retain their original whole-policy digests; an absent or null historical descriptor selects that version. Keep those implementations available while accepted work can still execute. Changing an experiment-only profile does not change a production profile's identity.

Publish a new named policy version for changed behavior, and retain earlier definitions and executors. Do not overwrite a registered version or edit a run's saved descriptor. Unknown versions, altered digests and experimental profiles in a production run remain incompatible. Clarification refuses an incompatible policy before changing the brief or issuing a resumption ticket. Preserve saved work and obtain a linked follow-up with a fresh preflight when the original implementation is unavailable. Funding, expiry, provider request-contract and execution-fence checks still apply independently. Study arms also retain their frozen profile descriptors. See [Discussion policy versions](DISCUSSION_POLICY_ADR.md).

## Enable a bounded live text comparison

The operator must supply actual pinned models, supported capabilities, conservative prices, funding and provider credentials. No prices or model identifiers are inferred from the presence of a key. The authoritative nonsecret file contract is [ProviderConfiguration](../backend/src/round_robin/schemas/provider_configuration.py).

New receipts distinguish the requested model from the provider-reported model and retain optional reasoning counts and request/response identifiers. Missing reported metadata stays unknown. Saved report coverage and exports retain the selected receipt; old reports are not backfilled. A returned alias does not prove a pinned deployment. See [Provider provenance](PROVIDER_PROVENANCE_ADR.md) for the field meanings and study comparison annotations.

The file requires all three provider models; versioned input/output prices and a bounded billable output/reasoning allowance; capability evidence and dates; prompt/schema/configuration versions; expiry; limits and protected finishing resources; an ordered moderator fallback policy; the Anthropic API version; and explicit owner/deployment daily and monthly caps. Unsupported, expired or changed configurations fail closed. The implemented text protocol is `independent_review_provisional`; deeper debate is not silently enabled.

Inspect the schema without supplying credentials:

```sh
PYTHONPATH=backend/src uv run python -c 'import json; from round_robin.schemas.provider_configuration import ProviderConfiguration; print(json.dumps(ProviderConfiguration.model_json_schema(), indent=2))'
```

Keep the configuration in a private operator-controlled file, set `ROUND_ROBIN_PROVIDER_CONFIG_FILE` to its absolute path and inject `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GEMINI_API_KEY` into server/worker processes through the operator's secret handling. Do not put secrets in that JSON, browser storage, source control, command bodies or verification output.

Use a separate live process environment; `pnpm dev` deliberately keeps its processes simulated:

`ROUND_ROBIN_EXECUTION_MODE=simulated` rejects new live preflights and Start
requests. A simulated dispatcher keeps live work pending, and a simulated
worker cannot authorize another paid attempt. Apply the same explicit live mode
to the API, dispatcher and worker processes. Environment changes take effect
when each process restarts. Use `ops spend-lock` to lock spending through the
shared policy while processes are running. Already-paid receipts and existing
charges remain recoverable; cancellation and finalization can still proceed.

```sh
export PYTHONPATH="$PWD/backend/src"
export ROUND_ROBIN_ENV=development
export ROUND_ROBIN_EXECUTION_MODE=live
export ROUND_ROBIN_PAID_ACCESS=1
export ROUND_ROBIN_BROKER_URL=redis://127.0.0.1:56379/0
uv run alembic upgrade head
uv run python -m round_robin.ops config-check
uv run python -m round_robin.ops spend-lock --unlock --owner owner_local
```

The configuration path and credentials must already be set. The explicit unlock applies configured caps to both deployment and the named owner. When text and image configurations are both present, each aggregate cap uses their lower value. Either invalid configured file blocks unlock. Existing settled charges, reservations and unknown liabilities are preserved.

Start the following as separate supervised processes using that same environment:

```sh
uv run uvicorn round_robin.app:app --host 127.0.0.1 --port 8000
uv run celery -A round_robin.worker.app:celery_app worker --pool=prefork --concurrency=3 --loglevel=WARNING
uv run python -m round_robin.dispatcher.service
pnpm --filter @round-robin/web dev
```

Live preflight also freezes the concrete request contract: the system instruction, strict output schema, request fields, output-token and packet bounds, and the correction policy. Each live dispatch checks this hash against the running code as well as the pinned operator configuration. A queued or resumed run with an absent or mismatched hash stops before a new send; a matching version label alone is insufficient. Preserve its original results and usage, then obtain a fresh preflight and explicit Start for the updated contract. Do not edit a saved hash or reset counters to resume old authority.

New live preflights for supported reasoning models also freeze the stage effort, output limits and retry policy. The funded `billable_output_bound_tokens` value still caps each request. A provider-confirmed output-token limit can lead to one changed retry within the existing logical call budget. The worker lowers effort when the first receipt shows that reasoning dominated and a lower setting is available. Otherwise it tries a higher output cap within the original allowance. It skips the retry if neither change fits. Existing accepted runs keep their frozen request contract. [Supported model controls](../backend/src/round_robin/providers/inference.py)

Profiled OpenAI attempts retain known incomplete reasons in the attempt receipt. Token-limit receipts retain reported output and reasoning counts when available. A confirmed output-cap stop with zero or missing billable output keeps spend unknown and retains the conservative reservation. An explicit content-filter response ends the step as a refusal and keeps any consistent usage receipt. Automatic retry, manual retry and provider fallback are unavailable for that refusal.

Reasoning synthesis and audit can stream for up to 150 seconds within the original active time. Ordinary calls have a 90-second ceiling. Every text call carries its worker deadline through adapter preparation and response reading, within the original task and claim windows. The provider transport checks the original lease cutoff before writing request bytes, including after connection setup. The preflight reflects the protected finishing time, and the authorization records the finite execution lease used by the worker and recovery. Text execution tasks use 175-second soft and 200-second hard limits with a 1,800-second Redis visibility timeout. Restart the text worker and dispatcher together when deploying these timing settings. [Failure-handling limits](FAILURE_HANDLING.md#retry-and-timeout-policy)


Text timing uses the optional operator `latency` object. Its `version` is `stage-latency-v1`; `basis` is `uncalibrated_assumption` or `measured_p50`; and `stage_p50_seconds` supplies exactly `intake`, `proposal`, `synthesis` and `audit`. Estimates must be finite and positive. Omission uses an explicitly uncalibrated 50 seconds per stage, not an empirical vendor measurement. For example:

```json
"latency": {
  "version": "stage-latency-v1",
  "basis": "uncalibrated_assumption",
  "stage_p50_seconds": {"intake": 50, "proposal": 50, "synthesis": 50, "audit": 50}
}
```

A useful deadline is `max(45 seconds, 1.2 × stage p50)`. It must fit inside the actual remaining active, task and claim windows. New preflight also requires the useful minimum to be strictly below each applicable 90/150-second provider ceiling, leaving preparation headroom. New preflight requires room for the intake and proposal useful windows, protected finishing time and 50 seconds of stage margins; with the default estimates that is 360 seconds for a 190-second tail or 480 seconds for a 310-second tail. It never extends the configured allowance. Preparation or commit delay can still close a window: the worker checks again before sending, and proven unsent work settles at zero without a provider request. Manual Retry uses the shared full-request recovery check, including the clamped reserve and other runs' capacity delay. Omitting the optional field preserves older operator serialization and hashes; the safety checks apply without the experimental flag, while existing paid receipts keep their original settlement authority.

The UI exposes live mode when the service reports a configured live profile. The user must still inspect the exact draft, recipients, approved public terms, protocol, limits and expiry, then Start. A preflight expires after ten minutes and can create only one run. Initial admission expires thirty minutes after accepted Start. Replaying the original command UUID reconciles its existing outcome; it does not create a fresh allowance.

Per-run, logical-step, owner and deployment limits all apply. Finishing money/calls/time are reserved before optional work. Caps constrain authorizations rather than guaranteeing an external bill. Lowering a policy can block remaining work; changing a frozen provider configuration requires a newly authorized comparison instead of silently substituting settings.

Temporary Fix 12 applies to new live preflights with
`ROUND_ROBIN_REAL_MODEL_V0=1`. They freeze
`finish_reserve_policy=real-model-v0-finish-reserve-v1`, a `finish_cost_plan` and
its hash. The protected synthesis/audit hold accounts for allowed retry and
vendor fallback paths within their shared logical-call budgets. The calculation
uses the saved operator prices and bounded packet/wire and billable output
allowances; it does not fetch current prices or infer a calibrated token ratio.
Preflight displays the conservative maximum USD and protected finish hold.
`expected_usd` is null and the UI labels expected cost unavailable: these safe
conservative overestimates are not measured expected costs.
Public research must stay disabled for this temporary cost plan; enabled or malformed research settings refuse Start before any spending.

An unbounded required path, unsupported context bound or worst-case plan that
does not fit the original allowance blocks preflight/Start before paid
authorization. This is a zero-spend refusal, not a paid provider probe. Fix 12
never raises `per_run_usd`, owner/deployment caps or grants funding. Review the
operator configuration and obtain a fresh preflight after an explicit change;
do not edit saved hashes, reset counters or increase limits automatically.
Saved runs accepted under earlier policies retain their original behavior, and
unflagged and simulated preflights keep the existing policy.

An audit response that fails its review or reports critical defects can trigger at most one corrective synthesis and a new audit by a provider different from the corrective synthesizer. This requires remaining original logical-role calls and infrastructure claims, request slots, active time and money for both stages. It reserves a new finish allocation against the existing run/owner/deployment caps. It does not reset any ceiling or replay intake and proposals. If the correction is unaffordable, unavailable or still defective, the saved report retains its limitations; this is not a guarantee that a model finds or fixes every defect.

### Linked follow-ups and selected reuse

A follow-up may explicitly select at most 24 exact parent evidence or claim records from the same owner and meeting. Preflight freezes their identities, versions and hashes; Start revalidates them. The child receives fresh scoped identities and recorded parent provenance. Unselected support is not imported implicitly, and time-sensitive support is marked unchecked rather than being made fresh by copying. Simulated claims remain fictional. Independent proposal requests see only explicitly imported claims, not sibling proposals' newly created claims.

Saving a follow-up draft does not stop its parent. To replace an active parent, the user must approve the parent version recorded in the new preflight and submit it with Start. Fencing the parent, recording its cancellation/finalization intent and creating the child commit in one transaction. A stale parent version, consumed preflight, changed selection, locked policy or full queue leaves the replacement uncommitted. Existing parent charges and uncertain requests remain counted; the new run is not a refund.

### Public research

Keep public research disabled during this audit. Its retained implementation requires an explicit `research` configuration with `pricing_version`, a conservative `per_request_usd` and an approved public region; enabling it still requires the registered research gates. Inject `BRAVE_SEARCH_API_KEY` only on the server/worker. The user approves public terms before Start. Private question text, quote contents and the private location field are not search fallbacks.

The service constructs allowlisted templates from approved term IDs, allows at most six queries and eight page attempts, validates every public destination/redirect and stores bounded passages. Search transport credentials go only to the configured search endpoint. Retrieved text remains unverified until its support is assessed; a successful fetch does not establish freshness or factual correctness.

## Usage uncertainty and user deletion

`usage-inspect` separates held/reserved, unknown and settled operations. Every non-released operation belongs to its original UTC authorization day and month, whether settled or unresolved. Daily/monthly caps count it in those periods; lifetime and per-run exposure retain it across rollover. Cancellation, worker expiry, a new run and a conservative operator booking do not settle an unknown request.

A deployment-wide $5 open-liability gate counts committed reserved and unknown external operations across all owners and periods, excluding finishing holds. At $5 or above it refuses a new live Start under the deployment/owner policy locks, before creating a run, consuming its preflight, replacing an active parent or scheduling outbox work. The gate does not interrupt already-started work, Retry, resume or paid-receipt settlement. Existing per-run and period caps still apply.

Finishing transfers are checked as their prospective ledger state. A new call adds its bound in its own authorization period; a consumed hold allocation gives credit only in the hold's period. A priced transfer also releases its unused allocation. One timestamp binds each policy check and its stored authorization row. Earlier-period holds cannot finance uncounted calls in a later period. See the [ledger attribution ADR](LEDGER_PERIOD_ATTRIBUTION_ADR.md).

Validated OpenAI cached reads are included once in the reported input count; Anthropic cache-read counts are added to its cache-miss input count. Both are booked at the frozen ordinary input rate as a conservative accounting upper bound. This is not a provider invoice, measured price or claimed cache discount. Positive cache writes, unsupported TTL products and contradictory or malformed cache metadata remain unknown. Raw usage is retained for reconciliation.

A complete, bounded recognized provider HTTP error envelope without usage or successful output can settle at zero. The request still consumed its actual call, and its retry/circuit handling remains visible. Malformed, truncated, timed-out, mixed-output or usage-bearing error responses retain uncertainty. A successful public search settles once at its original authorized fixed fee, including when a later content fence rejects its results. Missing outcomes after a lost search worker remain unknown.

While a receipt remains nonfinal, exposure retains the greater of its reserved bound and the highest observed amount. A later lower unknown receipt cannot release that exposure. Only a valid final settlement or definitive proof that the request was not sent can lower it. An expired lease can free a concurrency slot while its uncertain monetary liability stays counted.

If a dispatch pause or a temporary configuration or storage denial arrives during a text request, its verified receipt still records usage. The [storage recovery rules](#storage-or-backup-failure) explain when a response can still be saved during a durability pause. If an independent authority check denies the content, the worker discards it, fails the current authorized step and clears its lease. That step is never automatically sent again. Reconciliation can also settle an older stranded step when its completed discarded receipt matches the current authorization. Receipts without saved round and iteration identity can be recovered immediately only for the initial round and iteration. Other uncertain authorizations remain protected until their existing deadline. Missing or inconsistent receipt identity never authorizes a replacement send. Active deadlines are enforced before lease recovery, so an ambiguous step cannot hold the deployment's admission slot indefinitely. Unresolved charges remain counted.

Set `RR_OPERATION_ID` from the protected usage inspector and `RR_CONSERVATIVE_USD` from a documented conservative bound:

```sh
uv run python -m round_robin.ops usage-reconcile "$RR_OPERATION_ID" --conservative-usd "$RR_CONSERVATIVE_USD"
```

This leaves liability unknown and counted. Final reconciliation requires a genuine final provider receipt in `RR_PROVIDER_RECEIPT`, bound to the same operation, recorded provider and recorded provider request ID, with final usage evidence and reported USD cost:

```sh
uv run python -m round_robin.ops usage-reconcile "$RR_OPERATION_ID" --provider-receipt "$RR_PROVIDER_RECEIPT"
```

If the provider request identity is unresolved, only conservative booking is available until external accounting recovery establishes it. A receipt for another request cannot release this liability.

Meeting deletion first fsyncs a noncontent intent to `.local/deletion-manifest.jsonl` (the artifact directory's parent), then commits access revocation, execution fences, command tombstones and purge work. Content used across linked runs is covered by whole-meeting deletion. New reads/downloads are denied immediately after the tombstone commits; already delivered bytes cannot be recalled.

```sh
uv run python -m round_robin.ops purge-inspect
uv run python -m round_robin.ops purge-inspect --apply
```

The apply command reapplies the independent manifest and runs bounded retention cleanup. Temporary/failed uploads expire after one hour; regenerable exports after seven days. Saved reports, source history and outcomes remain until explicit meeting deletion. Active-storage purge and backup expiry are separate states. Retain the complete deletion manifest independently of database snapshots.

The dispatcher also runs cleanup once per minute. To run a bounded batch manually:

```sh
uv run python -m round_robin.ops retention
```

Command response payloads have a thirty-day replay window. After that window,
cleanup retains the owner, command UUID, request hash and committed outcome with
a payload digest. A repeated UUID cannot execute again; lookup and abandonment
report that its committed response is unavailable. This does not mark a live
meeting deleted. Unfinished resource receipts remain protected, and late
finalizers cannot restore expired payloads. Saved attestation responses use
authenticated references to their original event history and report version,
preserving exact replay without copying earlier notes into every receipt.
Compatible legacy responses are converted only when their saved response can be
reconstructed exactly. See [Receipt and backup retention](RECEIPT_RETENTION_ADR.md).

Each batch scans at most one hundred commands, eligible attempts, and hosted
session/login records per class, with retained cursors so protected rows do not
starve later cleanup. Only completed or cancelled outbox entries older than seven
days are removed. Request packets older than thirty days are compacted only for
terminal runs with completed, consistently settled accounting; scope fields and
the original request digest remain. Successful responses, reports, events,
steps, execution fences and unresolved charges remain intact. Expired, revoked
or malformed session/login records are removed; valid sessions remain usable.
Cleanup does not unlock spending or clear a durability failure.

## Storage or backup failure

An `ENOSPC`, `EDQUOT`, `EIO`, `EROFS`, `EACCES` or `EPERM` at a protected
artifact/deletion write or durability-proof boundary records a persistent durability
gate: `/ready` returns 503, new application writes and dispatch stop, and spending
is locked. Descriptor exhaustion (`EMFILE`/`ENFILE`), rendering errors and
read-only or unrelated route errors fail only the affected operation. A failed
backup retains its existing gate and replacement-backup requirement. A backup
refused solely because its snapshot exceeds the restoration size limit is a
capacity alert and preserves the previous durability and spending state.
Existing readable reports remain available, and Stop may still
commit its cancellation fence when the database is healthy. An export with failed
storage never becomes ready. Alerts contain fixed failure codes rather than
private file paths or report content. Before attempting the database gate, the
service atomically writes and fsyncs a private marker containing only a fixed
failure code and timestamp. Its default directory is `durability-control` beside
the artifact directory. For a separate operator control filesystem, set
`ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY` consistently on API, dispatcher,
workers and operator CLI; provision its private writable parent first. API and
worker checks honor this marker after a database outage or process restart.
Never remove marker files manually. If both the database and independent control
storage cannot persist the failure, external operator quarantine is required:
stop dispatch/workers and close writes until both stores are checked. Software
cannot promise persistence when every available persistence store has failed.

Running meetings pause instead of failing because of this gate. Their active
clock stops at the first recorded outage; repeated failures do not reset it.
Owner reads and Stop use that same cutoff even before the reconciler observes
an independent marker. The gate blocks new paid authorizations. A request whose
authorization committed ahead of the failure in the durability lock order may
still be sent once. Still-valid paid core meeting responses are saved once
when the database is healthy. When a response
arrives before the outage timestamp is available, the worker uses its receipt
persistence window to await the cutoff. An earlier failure can still be pending
when a later outage timestamp is visible. In that case, deadline finalization
and response retention wait for the earlier timestamp to resolve. The original
executor lease, the configuration expiry recorded at authorization, queue
tickets and cancellation or restoration fences still apply. If the cutoff
remains unavailable when the persistence window closes, the worker settles
usage and withholds the response content. A deadline reached before the outage
is still final.

This core meeting guarantee does not change the optional visual workspace's
receipt policy. An image response arriving under the gate retains its usage and
request identifier, but its image output is fenced; clearing the gate does not
retry that paid submission. The visual subsystem remains subject to its planned
quarantine and removal.

Restore capacity, inspect the underlying storage and preserve the original
history. Then run the operator probe, which requires at least 64 MiB free, fsyncs
a private write/delete and checks all retained ready export/visual/native assets:

```sh
uv run python -m round_robin.ops storage-check
```

A failed backup also requires a new successfully verified backup. After resolving
the fault, clear only the durability gate explicitly:

```sh
uv run python -m round_robin.ops storage-check --clear
```

The command keeps a committed database gate closed while it proves storage and
durably removes markers, then confirms the database clear. Readers also treat an
unfinished recovery interval as closed; a failed proof or unconfirmed clear
restores the known gate and original checkpoints. A marker from a failed backup
still requires a newer verified backup even if its original database write failed.
This does not unlock spending, clear restoration quarantine, end a drain or remove
a dispatch lock that existed before the storage failure. Inspect those controls
separately. A corrupt retained artifact prevents clearing the gate;
recover it or explicitly apply the relevant deletion/retention policy first.
After those controls and applicable deployment/owner funding locks are cleared,
reconciliation resumes the same meetings and remaining allowances. Storage clear
alone does not resume a live meeting's active clock while spending is locked.
Initial and resumption queue tickets keep their original 30-minute wall-clock
expiry; an outage does not renew expired authorization.

## Backup and synthetic restoration

Use private independently retained backup storage. The initial operating policy is a daily backup with seven-day snapshot retention, fourteen-day noncontent log retention and an active-purge target of twenty-four hours. Configure those schedules/storage lifecycles in the operator environment; the CLI does not install a scheduler or prune arbitrary backup directories. The proposed twenty-four-hour recovery point and four-hour recovery time remain targets until a timed staging exercise proves them.

Choose a new private directory in `RR_BACKUP_DIRECTORY` for each backup:

```sh
umask 077
uv run python -m round_robin.ops backup "$RR_BACKUP_DIRECTORY"
```

The backup uses a consistent PostgreSQL snapshot and includes referenced export and optional native/visual assets with hashes. It refuses to overwrite an existing backup. Keep the current deletion manifest independently available after the snapshot; restoring only the old manifest would resurrect later deletions.

Database rows are streamed into the version-one JSON snapshot with incremental
UTF-8 byte counting and SHA-256 hashing. The restoration limit remains 512 MiB;
non-ASCII text is stored directly rather than expanded into ASCII escapes.
Crossing that limit removes the unpublished backup and produces
`status: backup_too_large`, `saved: false`, the byte limit, an observed lower
bound, and the last verified backup identity when available. The CLI exits with
code 2. Preserve existing backups, run retention or delete unneeded meetings,
then retry into a new directory. A size refusal neither advances verification
nor clears an existing gate. Actual I/O, database, manifest or integrity failures
still require the storage recovery procedure above.

`restore-verify` deliberately accepts only a new synthetic SQLite `restore_test` file or an empty loopback PostgreSQL database whose name ends `_restore_test`. It refuses production/nonempty targets. Set `ROUND_ROBIN_RESTORE_TEST_DATABASE_URL` to that explicit disposable target and choose an empty artifact directory:

```sh
uv run python -m round_robin.ops restore-verify "$RR_BACKUP_DIRECTORY" --target-artifacts "$RR_RESTORE_ARTIFACT_DIRECTORY"
```

The restore migrates the empty target, persistently closes reads/dispatch/spending before importing content, verifies asset hashes, reapplies the complete current deletion manifest, revokes restored sessions, advances the deployment epoch and quarantines old active work. Authorized unresolved requests remain unknown. Failure leaves the target closed. There is no automatic restoration activation or paid-work replay; a production cutover needs its own reviewed reconciliation and staging evidence.

## Frontend framing protection

The Next development server and `scripts/serve_prototype.py` send `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY` on their responses. Open the workspace directly in its own browser tab. Its browser check withholds workspace controls and startup requests until it confirms that the page is top-level; a framed page or a failed check stays on an inert opening instruction. This JavaScript fallback also protects the mounted workspace if an export host omits the headers. JavaScript must be enabled to activate the workspace.

A production build still uses `output: 'export'`. Next development `headers()` settings do not add response headers to the exported HTML. Every server, proxy or CDN that serves the frontend export must send both enforcing headers on all frontend responses, including `/`, `/live`, `/design`, `.html` aliases, redirects and error/fallback documents. A CSP meta tag cannot supply `frame-ancestors` protection. The loopback Python preview is for browser verification; it is not a hosted deployment setup.

For nginx, include these in the frontend-serving server/location, alongside its other required headers:

```nginx
add_header Content-Security-Policy "frame-ancestors 'none'" always;
add_header X-Frame-Options "DENY" always;
```

If the frontend already has a stricter CSP, retain its other directives and include `frame-ancestors 'none'` in that policy. Preserve existing stricter API policies. Account for nginx header inheritance and later location/CDN overrides so the headers remain present on aliases and errors; configure the equivalent behavior on other hosts.

Check the actual serving responses, including statuses and both headers, after starting the intended server:

```sh
RR_WEB_ORIGIN=http://127.0.0.1:3000
for RR_WEB_PATH in / /live /design /live.html /design.html /404.html /missing-page; do
  curl --silent --show-error --dump-header - --output /dev/null "${RR_WEB_ORIGIN}${RR_WEB_PATH}"
done
curl --silent --show-error --head "${RR_WEB_ORIGIN}/live"
```

Repeat with the actual hosted HTTPS origin after proxy/CDN configuration. Each response, including redirects and errors, must contain `Content-Security-Policy` enforcing `frame-ancestors 'none'` and `X-Frame-Options: DENY`; a successful build or a header on an API response does not establish this. Also open `/`, `/live` and `/design` directly to check that ordinary workspace startup still works.

## Invited hosted profile

No deployment is performed by this runbook. Before internet exposure, configure the following explicitly and validate them in isolated staging:

| Setting | Required meaning |
| --- | --- |
| `ROUND_ROBIN_ENV` | A non-development profile; never expose the local identity through a proxy |
| `ROUND_ROBIN_HOSTED_ENABLED=1` | Explicit hosted-access configuration |
| `ROUND_ROBIN_PUBLIC_ORIGIN` | One credential-free HTTPS origin for the frontend, `/api` and `/auth` |
| `ROUND_ROBIN_OIDC_ISSUER` | The configured HTTPS OIDC issuer |
| `ROUND_ROBIN_OIDC_CLIENT_ID`, `ROUND_ROBIN_OIDC_CLIENT_SECRET` | Private Authlib client configuration; register the exact `/auth/callback` URI |
| `ROUND_ROBIN_INVITE_ALLOWLIST` | JSON pairs of actual issuer and immutable subject; email addresses are not the identity key |
| `ROUND_ROBIN_COMMAND_HASH_KEY` | A persistent private key of at least thirty-two characters, shared by migrations, API and workers across compatible restarts and restores |
| `ROUND_ROBIN_HOSTED_QUOTAS_CONFIGURED=1` | Operator-reviewed queue, storage, export and spending quotas |
| `ROUND_ROBIN_PRIVATE_STORAGE_CONFIGURED=1` | Private artifact/database/broker storage and access boundaries |
| `ROUND_ROBIN_RETENTION_CONFIGURED=1` | Disclosed retention, independent deletion manifest and backup policy |

Build the web application with an empty `NEXT_PUBLIC_ROUND_ROBIN_API_URL` for relative same-origin requests. The reverse proxy must terminate TLS, route `/api` and `/auth` privately to FastAPI, pass SSE without buffering and preserve cancellation/session disconnect behavior. Keep PostgreSQL/Redis private and authenticated. The Compose credentials are local development settings.

Authlib handles authorization code, PKCE, state and nonce verification. Login state and session records are stored server-side; browser cookies contain opaque tokens. Session cookies are Secure/HttpOnly/SameSite=Lax. Sessions expire after thirty idle minutes or twelve absolute hours. Commands require the session CSRF token and allowed origin; revocation is checked at protected command/read and SSE heartbeat boundaries. Provider credentials and funding remain operator-owned.

Verify two real staging identities across routes, streams, source downloads and exports, session expiry/logout/CSRF, private storage, quotas, proxy behavior, deletion and timed restore. Automated local identity tests are supporting implementation evidence; they do not establish a hosted staging pass.

## Optional raster and native outputs

Keep visual features off during this audit. The retained implementation details below do not establish the required re-enablement gates.

The core dispatcher no longer imports the optional image worker or publishes image jobs. It runs broker-independent recovery for saved image authorizations even while visual features are disabled. Existing authorized work that outlives its saved lease becomes an unknown outcome without clearing its reserved or recorded exposure; only the correctly linked storage hold is released. Saved admission/active deadlines and terminal unused review holds continue to be cleaned up. Deleted operation tombstones and unknown billing are retained. Missing image funding variables in the text dispatcher do not quarantine otherwise current visual sessions.

Keep visual features disabled during the ordered quarantine. This change does not start an image maintenance/dispatch service or re-enable images. Any future image re-enablement must explicitly provide and verify image-only maintenance/dispatch, its funding environment and broker isolation; the text dispatcher will not deliver queued image operations. The synthetic image-process integration fixture owns a separate image-only maintenance loop solely to retain its existing recovery/at-most-once regression coverage. Existing authorized calls may already have reached a provider, and disabling future dispatch neither cancels those requests nor refunds uncertain charges.

`ROUND_ROBIN_VISUAL_ENABLED=1` opens the optional visual workspace. Live generation/editing/vision additionally requires `ROUND_ROBIN_PAID_ACCESS=1` and a validated `ROUND_ROBIN_IMAGE_CONFIG_FILE`. Inspect [ImageProviderConfiguration](../backend/src/round_robin/providers/images.py) for the authoritative schema. It binds actual generator/critic models, capabilities, conservative whole-request image/vision bounds, reasoning exposure, expiry and owner/deployment caps. Two distinct actual critics outside the generator are required for complete generated-image review. Keys remain server-side.

Use the same explicit `spend-lock --unlock --owner ...` workflow. Image-only funding is supported; if text and image files are both configured, their lower aggregate caps apply. Image funding does not authorize a user session or start inference by itself.

Image tasks use an isolated broker namespace and long-call worker:

```sh
export ROUND_ROBIN_IMAGE_BROKER_URL=redis://127.0.0.1:56379/1
uv run celery -A round_robin.worker.image_tasks:image_app worker --concurrency=1 --pool=prefork --loglevel=WARNING -Q round_robin_images
```

Do not use the ordinary worker broker database for this worker. The image worker has a 630-second soft limit, 660-second hard limit, 900-second broker visibility, 720-second lease and ten-second heartbeat. OpenAI Images support is synchronous; no unsupported job lookup/cancellation endpoint is assumed. Valid pixels can still have unknown final billing.

Text finishing-time checks use text executor leases only, so a healthy image's longer lease cannot discard text proposals. Request admission retains the application-wide maximum of three locally authorized/in-flight model attempts and two per provider. A new or requeued text run waits for one slot on every planned provider before its active interval begins; queued capacity waits do not consume its active allowance. Newly authorized image work yields while a text run holds executing admission, including the gap before its first worker starts. Already authorized image calls may finish while text runs, and capacity waits after text admission still consume active time. Text admission reads bounded noncontent executor authority from the core budget ledger; it does not import visual modules or query optional visual tables. Image admission also enforces its generation/provider limits. Trustworthy image completion records that its local executor finished even when billing remains unknown. Older records without completion evidence retain only the original authorization's 720-second bound, including after deletion; an unreadable provider conservatively occupies a slot for each provider until that same expiry. Deleted or malformed optional visual payloads cannot extend this bound or veto text admission on their own. Capacity expiry never settles or releases an uncertain charge, renews authorization, resends the old operation or restores deleted content.

Optional design controls cap V1–V3, four image submissions, twenty-four shared inference calls, bounded polling and 1,800 active seconds. Demand, independent review and human improvement/regression evaluation remain required before a visual release.

Structured diagrams additionally require `ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED=1`. They accept bounded typed nodes/relationships rather than executable SVG input.

### Quarantined native interfaces

Executable native interfaces are disabled in local and hosted modes. Neither
`ROUND_ROBIN_NATIVE_INTERFACE_ENABLED=1` nor a configured
`ROUND_ROBIN_NATIVE_RENDERER_IMAGE` enables them. Capabilities report the native
interface renderer as disabled. A valid native-interface command is rejected
before command replay, renderer reservations, attempt counters or source execution.

Direct Python rendering also refuses Docker invocation, and the standalone Node
runner uses a fixed disabled runtime that cannot launch Chromium. The renderer
image definition and synthetic validation/receipt tests are retained pending the
visual subsystem's archive/removal; they do not authorize execution or establish
a secure browser isolation boundary. Do not grant the API access to the Docker
daemon or build/run a native-renderer container to bypass this quarantine.

Existing saved interface sources remain owner-scoped `text/plain` attachments
with the download sandbox and framing protections. Their bytes are not executed
on the application origin. Structured diagram rendering retains its separate
domain gate. The old actual-native Docker verification profile is unavailable
during quarantine; default skipped cases are not successful render evidence.

Re-enablement requires its own reviewed isolation design and the owner decisions
recorded in the improvement plan. There is no runtime flag for re-enablement.

## Reproduce verification

Use a separate shell without production provider credentials. The default test profile refuses them and blocks external traffic.

```sh
uv run pytest -q
pnpm contracts:check
pnpm typecheck
pnpm build
uv run python scripts/verify.py
```

Service verification requires the running Compose services, a separate `round_robin_test` PostgreSQL database and reserved Redis databases 14 (core) and 15 (image process fixtures). Create the test database once if it does not already exist:

```sh
docker compose exec -T postgres createdb -U round_robin round_robin_test
```

Stop the dev supervisor so ports 3000 and 8000 are free, then run:

```sh
uv run python scripts/verify.py --services
```

The service lane creates disposable schemas/queues and generated restore-test databases, runs actual workers/dispatcher and browser journeys, and removes only resources it created. The executable native profile is quarantined: `--native` exits with status 2 before checks or resource creation. Retained synthetic native tests use inert transports and do not establish actual browser execution. The combined record is written to `.local/evidence/implementation-checks.json` by default and retains command outcomes and sanitized diagnostics.

For the complete audit profile, use the same disposable services, leave ports 3000 and 8000 free, and run:

```sh
pnpm audit:full
```

Each invocation requires a new output directory and exclusively owns fresh coverage captures. To choose a location, use `pnpm audit:full --output test-results/audit-unique-run`; an existing directory is rejected. The profile runs service verification, frontend unit and browser checks, source-instrumented frontend/native coverage and Python branch coverage, then requires **strictly greater than 95% line and branch coverage in every service group**. Python groups are each backend package plus application, migrations, experiments and tooling; frontend and native renderer are separate groups. Aggregate repository coverage cannot hide a failing group. The frontend source checker also requires its aggregate statement and function coverage to exceed 95%.

The gate binds production sources and verification inputs to the captured manifest, rejects changed/missing source or mismatched captures, and includes unexecuted current production files in the denominator. Only nonexecutable Protocol declarations may use the existing Python omission. A successful subprocess exit without affirmative final verification and coverage records is insufficient. Inspect `audit-checks.json`, `checks.json`, `service-coverage.json`, source manifests and per-step logs in the invocation directory. The [services CI job](../.github/workflows/verification.yml) runs this same full profile with PostgreSQL and Redis; the offline CI lane remains separate.

The [fresh audit report](evidence/exhaustive-audit/REPORT.md) records the final invocation and its actual results. Coverage measures exercised code, not the absence of vulnerabilities or every concurrency ordering. The local audit also demonstrated that Docker VM disk exhaustion can stop PostgreSQL: check available VM space before building comparison images, preserve database volumes, and remove only identified disposable artifacts when recovering. Do not use a global prune as a substitute for identifying ownership.

The [historical container security record](evidence/exhaustive-audit/container-security.md) records the tested image, binary hashes, Chrome Beta provenance and unresolved advisories at that scan. It does not establish current isolation or authorize native execution. The renderer image definition is retained for archival work; current verification does not build or run it.

| Surface | Reproducible checks |
| --- | --- |
| Draft/preflight/commands/history/typing | `backend/tests/test_api.py`, `test_application_contracts.py`, `test_provider_configuration.py` |
| Real PostgreSQL races and stale identity refresh | `backend/tests/integration/test_postgres_api.py` |
| Actual PostgreSQL backup/restore and deletion replay | `backend/tests/integration/test_postgres_restore.py` |
| Actual separate image queue, committed authorization, pixel critics and killed-worker uncertainty | `backend/tests/integration/test_image_processes.py` |
| Session isolation/expiry/CSRF and conservative recovery | `backend/tests/test_hosted.py`, `test_operations.py` |
| Actual pinned TLS, SNI/Host, certificate and deadline behavior | `backend/tests/test_fetcher_transport.py`, with `ROUND_ROBIN_TEST_ALLOW_LOOPBACK=1` |
| Native execution quarantine; retained synthetic packet and receipt checks | `backend/tests/test_native_quarantine.py`, `test_native_verifier_quarantine.py`; `test_native_renderer.py` remains a historical opt-in suite, skipped by default and not successful render evidence |

Human discovery/comprehension, bounded funded provider comparisons, held-out quality, measured product economics and hosted staging remain separate evidence obligations. No command here contacts participants, sends messages, deploys a service or authorizes a paid evaluation batch merely by being documented.
