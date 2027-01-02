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
| `ROUND_ROBIN_REAL_MODEL_V0` | `0`; only `1` turns on the Phase-0 real-model flag, which preflight freezes into each run (see 'The real-model flag (Phase 0)' below) |
| `ROUND_ROBIN_COUNCIL` | `0`; only `1` lets preflight and Start take protocol `council-v1` at depth `quick`, the Council-Quick meeting ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md)) |
| `ROUND_ROBIN_TASK_QUEUE` | `round_robin`; verification uses a separate generated queue |

The saved sample remains fictional. Simulated runs process the user's actual saved brief through simulated adapters and retain that label in their reports. Saving or correcting a draft, preflight, reading evidence and exporting an existing report require no inference.

## Operator commands and service lifecycle

Run these from the repository root with the same database, artifact and funding environment as the service:

```sh
export PYTHONPATH="$PWD/backend/src"
uv run python -m round_robin.ops config-check
uv run python -m round_robin.ops usage-inspect
uv run python -m round_robin.ops purge-inspect
```

`config-check` validates the configured profile and actual migration head without calling providers. `/health` reports process/configuration state; `/ready` also checks database/schema compatibility and restoration quarantine. A configured funding flag does not prove a provider connection or override policy locks.

```sh
uv run python -m round_robin.ops drain
uv run python -m round_robin.ops drain --off
uv run python -m round_robin.ops spend-lock
```

Drain pauses new admission while admitted work can finish within its original limits. The spend lock blocks new paid authorizations; requests authorized before the lock or cancellation can still finish and incur charges. Unknown exposure remains counted. `drain --off` does not clear restoration quarantine or unlock spending.

One meeting's failure stops only that meeting ([ADR 0003](adr/0003-one-runs-failure-stops-only-that-run.md)). If a run's next step or its report raises an unexpected error (a report that fails its final publication check, say), the run ends `failed` (`cancelled` if its owner had pressed Stop) with stop reason `report_publication_blocked` and no report. Its contributions, attempts and settled usage are kept. Its activity shows a `run.report_publication_blocked` event, and the worker or dispatcher logs `Run <id> stopped with report_publication_blocked: the <where> raised <error type> at stage <stage>`. Neither names private text. If the run's saved configuration was valid JSON but not a mapping, the quarantine keeps it unchanged under `unexpected_configuration` in the run's configuration, for its repair. The dispatcher keeps dispatching every other meeting. When one run's saved state cannot be read while its work is published or republished, it logs `Dispatcher <dispatch|republication> of outbox item <id> for run <id> raised <error type>`, and the item either waits 30 seconds or, once its run has finished, is retired unsent. A run, finish release or orphaned attempt that one reconciler pass cannot handle is logged as `Dispatcher <work> <id> was left for the next pass after <error type>`. Any other error of one of its phases is logged as `Dispatcher <phase> phase failed with <error type>`, then retried on its next iteration. These lines repeat while the saved state stays unreadable, and they name the run to inspect. Keep the logs, reproduce the error from the run's saved records in a disposable environment, and have the owner start a new run once it is fixed. A quarantined run is never retried in place.

For an upgrade, drain, wait for admitted work to settle, stop application processes, take a private backup, apply `uv run alembic upgrade head`, then restart compatible API/workers/dispatcher and check `/ready`. Run migrations before workers. The `e7209a4f361c` migration adds immutable `claim_versions` and `reuse_records`. The `6682d49e23b1` migration seals saved reports: it adds their digest and seal columns and, applied online with the deployment's `ROUND_ROBIN_COMMAND_HASH_KEY`, seals every report version and committed contribution already saved, as it stands, so take the backup first. Offline SQL output (`alembic upgrade head --sql`) cannot read rows and seals nothing, and every report saved before it then stays unreadable, so apply this revision online. A report or contribution whose saved JSON cannot be decoded, or whose run has a publication or commit event that could name it and cannot be decoded, or a report one of whose cited passages cannot be, is left unsealed and stays unreadable, and the upgrade logs how many it left. If the upgrade fails part way, remove the cause and run it again: it adds only the columns that are missing (on SQLite a failed attempt keeps the columns it added). If it ran with a key other than the services' key, every report it sealed is refused (`seal_key_changed` in the log): with the services stopped, run `uv run alembic downgrade e7209a4f361c` (which reverts only `6682d49e23b1` while it is the newest revision), then `uv run alembic upgrade head` with the deployment's key ([ADR 0012](adr/0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md), "Operating the seal"); with `b2bdcb365cfd` applied, that downgrade also reverts it, which drops the Council's tables and their rows. The current `b2bdcb365cfd` migration adds the Council's tables (`protocol_specs`, `frames`, `frame_options`, `frame_criteria`, `seats`, `cells`, `positions`, `quotes` and `decisions`), in which a council meeting stores its rows ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md)), and three nullable columns and a unique index on `steps`; it changes no existing row, and its downgrade drops them ([ADR 0028](adr/0028-each-council-run-pins-an-immutable-protocol-spec-and-council-state-lives-in-constrained-tables.md)). Deploy the matching API, worker and operator code together. Backups include `claim_versions` and `reuse_records`, and whole-meeting deletion purges claims and reuse records along with their linked content. Backups also include the Council's tables, and whole-meeting deletion deletes the council rows of the meeting's runs and clears the digest of the packet each of their steps was sent; the stored protocol specs stay, as no run owns one. Restore verification requires the complete table inventory and matching schema revision; an older backup is not silently accepted by a newer restore implementation. Preserve the compatible restore toolchain and original snapshot during an upgrade. A binary rollback must retain compatible database/accounting/deletion history; do not rewind the database or replay paid commands to make an old binary appear compatible. A release from before [ADR 0016](adr/0016-a-quote-line-counts-by-its-unit-schedule-and-rate-lines.md) cannot read a saved brief that uses its quote terms (a quarterly or annual line, a term or start month, a tax or exchange rate line, or a present-value rate) or a saved report that carries a present value, so after a rollback past it those briefs and reports stay unreadable until the roll-forward. Likewise a release from before [ADR 0018](adr/0018-a-decision-holds-only-while-its-dated-inputs-do.md) cannot read a saved brief that dates a quote line (`quote_date`); the reports published after it add no field, so they stay readable after such a rollback.

Each meeting pins the discussion-protocol version that is current at its preflight and executes it to its end: its stage graph, quorum, correction allowance, finishing time and margin, and the rules that open its obligations ([ADR 0013](adr/0013-every-run-executes-the-protocol-version-it-pinned.md)). A council meeting pins that version too and is refused at its next step (`discussion_policy_incompatible`) when the running code lacks it, but it runs the stages and quorum of the protocol spec it pins and opens no obligations; so refused, it ends as `orchestration/council.py` `finalize` ends a council run ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md)). A release that changes any of them adds a new version to `orchestration/protocol.py` `POLICY_VERSIONS` (and a new opening-rule set to `research/discussion.py` `OPENING_RULES`) and makes it current; it never edits or removes a released one, and the code refuses a version the executor cannot run as stated. Meetings that are queued, running or awaiting their owner's answers when it is deployed then finish under the version they started with, so meetings in flight need no drain for a protocol change. The API, workers and dispatcher must still run the same release, so upgrade them with the stop, migrate and restart procedure above: a worker of an older release refuses a meeting pinned to a version it lacks, exactly as after a rollback. A release that lengthens the finishing time or the margin raises the least active time: preflight then refuses, for new meetings, an operator file whose `limits.active_seconds` no longer holds it, while live meetings already accepted keep running on the file they froze, checked against their own version. Raise `active_seconds` in that file only when no live meeting is in flight, because a changed file stops them (`frozen_configuration_changed`). Roll back only to a release that still holds every version a meeting in progress has pinned. A meeting whose version the running code lacks is refused at its next step (`discussion_policy_incompatible`) and ends with a report of the work it saved, which is the limited report of [ADR 0003](adr/0003-one-runs-failure-stops-only-that-run.md) if the running code's opening rules do not reproduce its saved obligations. A meeting awaiting its owner's answers whose version the running code lacks refuses the answer with 409 `discussion_policy_incompatible` and keeps waiting, so the same answer is accepted after a roll-forward; no Retry is offered for a meeting whose version the running code lacks. The request contract (prompts and schemas) is outside these versions: a change to it still stops live meetings in flight before their next send (see "Live preflight also freezes the concrete request contract" below).

## Enable a bounded live text comparison

The operator must supply actual pinned models, supported capabilities, conservative prices, funding and provider credentials. No prices or model identifiers are inferred from the presence of a key. The authoritative nonsecret file contract is [ProviderConfiguration](../backend/src/round_robin/schemas/provider_configuration.py).

The file requires all three provider models; versioned input/output prices and a bounded billable output/reasoning allowance (the ledger has one rate for each model, so enter the highest one the model can be charged at: Claude Haiku 5.5, for example, costs five times as much for a prompt over 100,000 tokens, by Anthropic's pricing page read 2027-01-02); capability evidence and dates; prompt/schema/configuration versions; expiry; limits and protected finishing resources; an ordered moderator fallback policy; the Anthropic API version; and explicit owner/deployment daily and monthly caps. The active time (`limits.active_seconds`) must hold intake's 120-second and the proposals' 240-second stage timeouts, then the protected finishing time (`finish_policy.reserved_active_seconds`, never less than 190 seconds) and a 25-second margin: at least 575 seconds with the default 190, so a finishing time above 215 seconds does not fit the 600-second maximum (docs/adr/0009). Unsupported, expired or changed configurations fail closed. The implemented text protocol is `independent_review_provisional`; deeper debate is not silently enabled.

Inspect the schema without supplying credentials:

```sh
PYTHONPATH=backend/src uv run python -c 'import json; from round_robin.schemas.provider_configuration import ProviderConfiguration; print(json.dumps(ProviderConfiguration.model_json_schema(), indent=2))'
```

Keep the configuration in a private operator-controlled file, set `ROUND_ROBIN_PROVIDER_CONFIG_FILE` to its absolute path and inject `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` and `GEMINI_API_KEY` into server/worker processes through the operator's secret handling. Do not put secrets in that JSON, browser storage, source control, command bodies or verification output.

Use a separate live process environment; `pnpm dev` deliberately keeps its processes simulated:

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

### Reasoning effort and output caps

Current models reason before they answer, and every vendor counts that reasoning against the same output cap as the answer. Each stage therefore sends a reasoning effort (low for intake and evidence review, medium otherwise) and a cap that holds its answer budget plus that effort's reasoning allowance: 6,144 tokens for intake and 16,384 for proposals, synthesis and audit, at most 24,576 ([ADR 0007](adr/0007-a-truncated-answer-is-never-sent-again-unchanged.md)). Preflight freezes them into each run. Two optional fields of the provider configuration change them:

- `stage_efforts`, for example `{"audit": "high"}`, sets a stage's effort (`low`, `medium` or `high`); its cap follows the effort.
- `capabilities.<provider>.reasoning_efforts` lists the efforts the pinned model accepts. Leave it out for a current reasoning model, which accepts all three. Set it to `[]` for a model that takes no reasoning control, such as a non-reasoning OpenAI model, Gemini 2.5 or Claude Haiku 4.5: its requests then carry none. A stage effort that a configured model does not accept is refused when the file is read. A council's calls ask for `low`, so a live council preflight refuses a model whose list lacks it; a model with an empty list is taken ([ADR 0032](adr/0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md)).

The requests of a council's openings and clerk take their effort and cap from their pinned stages instead, in council-quick-v2 low and 16,000 tokens for an opening and low and 8,000 for the clerk, which `stage_efforts` does not change ([ADR 0029](adr/0029-council-quick-is-the-first-runnable-council.md)). No request's cap exceeds the provider's `billable_output_bound_tokens`, which the reservation already covers: with the minimum bound of 4,096, every stage is capped at 4,096 tokens, so raise the bound to give reasoning models room. Every call reserves the whole bound, though, and the protected finishing money is not yet sized from the stage caps (cost-latency-economics-1): with the default $0.40 finishing reserve and $10 per million output tokens, a bound of 16,384 leaves synthesis unfunded (`finish_money_reserve`), and 8,192 already refuses some audits. Raise `finish_policy.reserved_usd` with the bound. A truncated answer is retried once with a lower effort or a larger cap, never unchanged, including when the owner retries it after the automatic retry did not fit, or moved to a moderator's fallback provider; each attempt records the stop reason, the output and reasoning tokens and the cap and effort it was sent with. Stage timeouts are 120 seconds for intake, 150 for evidence review and 240 otherwise, and the worker's model-call task allows 420 seconds before its soft limit and 450 before its hard limit. A call may therefore outlast its 150-second execution lease: the worker's heartbeat renews the lease every 10 seconds while the call is in flight, through a deployment pause, a database error or a refused beat. Only a worker that cannot prove its authority for 150 seconds in a row, for example one cut off from the database, loses the result of a call still in flight; the reconciler then records the step as `worker_lost_after_authorization` and its usage as unknown. A live run started before these limits existed stops before its next send with `frozen_request_contract_changed`. No call is sent with a deadline under its stage's minimum viable deadline, 30 seconds for intake and 60 for proposals, synthesis and audit until calibration measures real latencies ([ADR 0010](adr/0010-a-call-is-sent-only-with-a-deadline-it-can-meet.md)): a meeting whose earlier stages ran long skips such a proposal, or ends with stop reason `deadline_infeasible` at its synthesis or audit, before any money is reserved, and Retry is offered only when the retried call would get its minimum.

### The real-model flag (Phase 0)

`ROUND_ROBIN_REAL_MODEL_V0=1` turns on the interim patches that let real models take part before the Council replaces this engine (IMPROVEMENT_PLAN 4.1 and 7.2; [ADR 0002](adr/0002-the-real-model-flag-is-frozen-per-run.md)). Only the exact value `1` turns it on. Set it in the API's environment: preflight freezes it into the run's configuration and request contract, and the run keeps it until it ends, whatever the setting is later. If it changes between preflight and Start, Start refuses the preflight as stale. A run started with the flag:

- measures each contribution's downstream footprint (three times its canonical bytes plus 640 bytes for each claim, objection, critical defect, dissent or objection response) and saves it with the contribution as `measurements.contribution_footprint`. It no longer rejects a paid, valid answer whose footprint exceeds 8,000 bytes, and no longer tells the advisers to fit one;
- accepts packets of up to 400,000 bytes, and up to 200,000 bytes for intake and proposals (without the flag, 128,000 and 48,000), so that natural peer answers and a full selection of 24 passages fit. The 24-passage and 2,000-character passage limits are unchanged, and each adapter still refuses, before sending, a request that does not fit the configured model's context window;
- sends each vendor only the JSON Schema keywords its documentation settles ([ADR 0021](adr/0021-each-vendor-is-sent-only-the-schema-keywords-its-documentation-settles.md)). Gemini is sent no `maxItems`, no `minItems` above 1, no numeric or length bounds and no `pattern`, so its schema compiles; OpenAI is sent no `minLength` or `maxLength` unless `capabilities.openai.schema_acceptance` records a probe for them (below), and a fine-tuned OpenAI model (an `ft:` id) only the structure; Claude's schema is unchanged. Every bound that is not sent is stated in the field's description and still enforced when the answer arrives;
- records a vendor's refusal of the output schema itself (OpenAI `invalid_json_schema`, Anthropic "Schema is too complex for compilation", a Gemini `INVALID_ARGUMENT` that names the schema's states or depth) as `provider_schema_rejected`, with the vendor's message saved with the attempt, and moves intake, synthesis or audit to its fallback provider at once instead of ending the meeting. A run without the flag still sends Gemini and OpenAI the full schema and records such a refusal as `provider_rejected_request`, so run real meetings with the flag.

OpenAI documents `minLength` and `maxLength` for its current models, but its validator has refused them before and fine-tuned models do not take them. A flagged run sends them only when the provider configuration records a conformance probe that accepted both on the pinned model and on the exact schema: `capabilities.openai.schema_acceptance` holds `model` (the pinned OpenAI model), `keywords` (`["minLength", "maxLength"]`), `schema_sha256`, `verified_at` and `evidence_version`. The digest is that of the schema the probe sent, which this prints:

```sh
PYTHONPATH=backend/src uv run python -c 'from round_robin.providers.http import flagged_wire_schemas; from round_robin.providers.structured import schema_digest; print(schema_digest(flagged_wire_schemas()["openai-length-keywords"]))'
```

The file is refused if the record names another model, a fine-tuned model or another provider. A record whose digest no longer matches, because the output schema changed, is ignored and the lengths move back into the descriptions until a new probe is recorded.

Preflight, Start and the owner's clarification check the input against the run's own initial ceiling, the one its intake and proposal requests use. A clarification uses the run's frozen value even after the API restarts with the flag changed. For a standard meeting, none of them compares the input with the configured model's context window (SESSION-RUNTIME-02). Its adapter counts each byte of the whole request as a token, and the window is 128,000 tokens unless the provider configuration sets `context_window_tokens`. With that default and a 4,096-token output bound, the largest proposal packet an adapter sends is about 110,000 bytes of plain text, and less when the text has many characters that JSON escapes or the output bound is larger. A flagged run with a larger input can pass preflight and then stop at intake or proposals with `context_limit`, before anything is sent or charged. A council meeting's preflight and Start do compare the input with the window, by the rule that its adapter applies too, which estimates 2.5 bytes a token; only the money that a council call reserves still counts each byte as one ([ADR 0032](adr/0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md)). Public research, which is off by default, keeps the standard rule: it adds passages only while the proposal packet stays within 48,000 bytes, and a flagged run whose own input is already larger gets no research passages (research records the `downstream_context_reserve` limitation).

Meetings run with the flag are experimental (IMPROVEMENT_PLAN, Phase 0b). The flag is deleted with the standard meeting, whose limits it raises. The test suite runs with the flag off: `backend/tests/conftest.py` removes an exported `ROUND_ROBIN_REAL_MODEL_V0`, so `uv run pytest -q` also works from the API's shell, and each flagged test sets the flag itself.

The UI exposes live mode when the service reports a configured live profile. The user must still inspect the exact draft, recipients, approved public terms, protocol, limits and expiry, then Start. A preflight expires after ten minutes and can create only one run. Initial admission expires thirty minutes after accepted Start. Replaying the original command UUID reconciles its existing outcome; it does not create a fresh allowance.

Per-run, logical-step, owner and deployment limits all apply. Finishing money/calls/time are reserved before optional work. Caps constrain authorizations rather than guaranteeing an external bill. Lowering a policy can block remaining work; changing a frozen provider configuration requires a newly authorized comparison instead of silently substituting settings.

An audit response that fails its review or reports critical defects can trigger at most one corrective synthesis and a new audit by a provider different from the corrective synthesizer. This requires remaining original logical-role calls and infrastructure claims, request slots, active time and money for both stages. It reserves a new finish allocation against the existing run/owner/deployment caps. It does not reset any ceiling or replay intake and proposals. If the correction is unaffordable, unavailable or still defective, the saved report retains its limitations; this is not a guarantee that a model finds or fixes every defect.

### Linked follow-ups and selected reuse

A follow-up may explicitly select at most 24 exact parent evidence or claim records from the same owner and meeting. Preflight freezes their identities, versions and hashes; Start revalidates them. The child receives fresh scoped identities and recorded parent provenance. Unselected support is not imported implicitly, and time-sensitive support is marked unchecked rather than being made fresh by copying. Simulated claims remain fictional. Independent proposal requests see only explicitly imported claims, not sibling proposals' newly created claims.

Saving a follow-up draft does not stop its parent. To replace an active parent, the user must approve the parent version recorded in the new preflight and submit it with Start. Fencing the parent, recording its cancellation/finalization intent and creating the child commit in one transaction. A stale parent version, consumed preflight, changed selection, locked policy or full queue leaves the replacement uncommitted. Existing parent charges and uncertain requests remain counted; the new run is not a refund.

### Public research

Research remains disabled unless the text configuration's `research` block explicitly enables it with `pricing_version`, a conservative `per_request_usd` and an approved public region. Inject `BRAVE_SEARCH_API_KEY` only on the server/worker. The user approves public terms before Start. Private question text, quote contents and the private location field are not search fallbacks.

The service constructs allowlisted templates from approved term IDs, allows at most six queries and eight page attempts, validates every public destination/redirect and stores bounded passages. Search transport credentials go only to the configured search endpoint. Retrieved text remains unverified until its support is assessed; a successful fetch does not establish freshness or factual correctness.

## Usage uncertainty and user deletion

`usage-inspect` separates held/reserved, unknown and settled operations. Every amount counts against the daily and monthly caps of the UTC day and month it was authorized in, whether settled, reserved or unknown; a finish hold, which can still be spent, counts in the current day and month while it is held. Reserved, unknown and held amounts of every period together are the deployment's open liability: a new meeting starts only while the open liability with its finish hold fits the open-liability cap, 5 USD unless the text configuration's `aggregate_funding.deployment_open_liability_usd` sets another (at least one finish reserve), which `spend-lock --unlock` records. A meeting refused by it fails at admission with `open_liability_cap_reached`, before it spends anything; meetings already running are never stopped by it ([ADR 0011](adr/0011-every-amount-counts-in-its-own-period-and-open-liability-is-capped.md)). A meeting that reaches a daily or monthly cap during its proposals skips each proposal whose reservation no longer fits, unsent and unpaid and with the cap's code in its report's coverage, and goes on with the proposals that fit: with two it goes on to the synthesis and the audit, and with fewer it ends with `insufficient_independent_proposals`. A daily or monthly cap still ends a meeting with the cap's code when it refuses the meeting's finish hold at admission, before the meeting spends anything or runs any step, or when it refuses the meeting's intake, synthesis or audit ([ADR 0014](adr/0014-a-cap-denial-skips-only-its-own-proposal.md)). An unknown request is not refunded by cancellation, worker expiry, a new run, calendar rollover or a conservative operator booking; only evidence settles it. A Google error response that carries Google's own error body settles at zero as not billed, because Google's billing rules charge no 4xx or 5xx error; OpenAI's and Anthropic's error responses stay unknown, because their references do not say. A connection that was never made settles as not sent, and a completed public search settles at its frozen `per_request_usd` with its pricing version. OpenAI caches prompts automatically, so a successful OpenAI call that reports cached or written input tokens is settled as reported at an upper bound of what OpenAI charges: cached reads at the ordinary input rate, cache writes at 1.25 times it for the default 30-minute lifetime and 2.5 times for the 12-hour one ([ADR 0008](adr/0008-only-a-token-limit-stop-is-retried-as-a-truncation.md)). Cache counts that are malformed or do not add up, and any nonzero Anthropic cache creation/read input (this deployment never asks Anthropic to cache), remain unknown rather than being settled at the ordinary input rate. Raw usage is retained for reconciliation.

While a receipt remains nonfinal, exposure retains the greater of its reserved bound and the highest observed amount. A later lower unknown receipt cannot release that exposure. Only a valid final settlement or definitive proof that the request was not sent can lower it. An expired lease can free a concurrency slot while its uncertain monetary liability stays counted.

Set `RR_OPERATION_ID` from the protected usage inspector and `RR_CONSERVATIVE_USD` from a documented conservative bound:

```sh
uv run python -m round_robin.ops usage-reconcile "$RR_OPERATION_ID" --conservative-usd "$RR_CONSERVATIVE_USD"
```

This leaves liability unknown and counted. Final reconciliation requires a genuine final provider receipt in `RR_PROVIDER_RECEIPT`, bound to the same operation, recorded provider and recorded provider request ID, with final usage evidence and reported USD cost:

```sh
uv run python -m round_robin.ops usage-reconcile "$RR_OPERATION_ID" --provider-receipt "$RR_PROVIDER_RECEIPT"
```

If the provider request identity is unresolved, for example after a timeout before any response header, a lost worker or a search, no receipt can settle the operation, and a receipt for another request cannot release this liability. Vendors bill a period's usage in aggregate, so book the vendor's final statement for a UTC day or month that ended at least an hour ago. `RR_STATEMENT` is a JSON file with the `provider` and `period` of the command, `"final": true`, the vendor's `statement_id`, its `total_usd` for this deployment's usage in the period and the `usage_evidence` it rests on:

```sh
uv run python -m round_robin.ops usage-book-statement --provider anthropic --period 2026-11 --statement "$RR_STATEMENT"
```

Each of that vendor's unknown or reserved operations authorized in the period (`brave_search` for searches) is then settled at the full amount it already counted, bound to the statement's digest, so no period's total falls and the open liability falls by exactly that amount. A statement larger than everything recorded and reserved for the vendor in the period is refused: settling at those bounds would undercount, so first explain the difference, an overrun or usage outside this deployment. After an upgrade, unknown operations from before it count in the open liability at once; book their periods' statements to start new meetings.

Meeting deletion first fsyncs a noncontent intent to `.local/deletion-manifest.jsonl` (the artifact directory's parent), then commits access revocation, execution fences, command tombstones and purge work. Content used across linked runs is covered by whole-meeting deletion. New reads/downloads are denied immediately after the tombstone commits; already delivered bytes cannot be recalled.

```sh
uv run python -m round_robin.ops purge-inspect
uv run python -m round_robin.ops purge-inspect --apply
```

One file can be deleted by itself: an upload that the saved draft does not select and that no review of its meeting was given (Delete beside the file in the workspace, or `DELETE /api/meetings/{meeting_id}/uploads/{upload_id}`; [ADR 0032](adr/0032-a-council-call-must-fit-its-model-before-its-meeting-starts.md)). Its text, name, hash and size are erased from the database at once. A preflight that named it, and that preflight's receipt, keep its hash and size until the meeting is deleted. No deletion manifest records it, so a restored older backup brings it back: delete it again. Before going back to a release that cannot read a council meeting's files, let the council meetings that were given files end: that release runs a waiting one without its files and stops one whose advisers are at work. It shows the decision of a finished one, but not its Board, and takes no attestation on it.

The apply command reapplies the independent manifest and runs bounded retention cleanup. Temporary/failed uploads expire after one hour; regenerable exports after seven days. Saved reports, source history and outcomes remain until explicit meeting deletion. Active-storage purge and backup expiry are separate states. Retain the complete deletion manifest independently of database snapshots.

## Storage or backup failure

An artifact write that fails with a durability errno (`ENOSPC`, `EDQUOT`, `EIO`
or `EROFS`: a full disk or quota, an I/O error, a read-only file system), or a
failed backup, records a persistent durability gate: `/ready` returns 503, new
application writes and dispatch stop, and spending is locked. Any other storage
error fails only its own export or request and changes nothing else: for example
`EMFILE` or `ENFILE` when a process runs out of file descriptors (macOS's default
limit is low), a permission error, or an error while an export is rendered. Retry
that export once the cause has passed. Existing readable reports remain available,
and Stop may still commit its cancellation fence when the database is healthy. An
export with failed storage never becomes ready. Alerts contain fixed failure codes rather than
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

The gate pauses meetings; it never ends them. While it holds, nothing new is
authorized: a queued meeting stays queued, a running meeting waits at its next
step, and a provider call already in flight keeps its paid result, which its
receipt saves to the database. Meetings awaiting the owner's input are not
affected. A paused meeting's active time keeps running, as any admitted time does
([FAILURE_HANDLING.md](FAILURE_HANDLING.md) OPS-02), so a meeting still waiting
when its active limit passes ends with `active_deadline_exceeded`, keeping its
saved contributions and freeing the admission slot. A queued meeting whose
30-minute admission ticket passes during the gate ends with `admission_expired`
when the meetings resume, with nothing sent.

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

The command removes markers only after the database clear commits; a marker from
a failed backup still requires a newer verified backup even if its original
database write failed. This does not unlock spending, clear restoration quarantine, end a drain or
remove a dispatch lock that existed before the storage failure. Inspect those
controls separately. A corrupt retained artifact prevents clearing the gate;
recover it or explicitly apply the relevant deletion/retention policy first.

Then run `spend-lock --unlock --owner ...` as for any funded deployment (see
'Enable a bounded live text comparison'). The paused meetings resume where they
stopped, without repeating a call that was in flight. Simulated meetings resume
as soon as the gate is cleared. Live meetings stay paused until the unlock: the
gate's own spending lock (`durability_spending_locked` in the deployment policy)
pauses them, so the time between the two commands cannot fail them. `spend-lock`
on its own remains the kill switch: it removes that mark, and a live meeting whose
next paid call it refuses ends with `spending_locked`. The marker and the database
flags each pause meetings on their own, so a gate recorded in only one of them,
because the other could not be written, behaves the same way
([ADR 0006](adr/0006-the-durability-gate-is-a-pause.md); [ADR 0004](adr/0004-every-receipt-settles-its-step.md)).

## Backup and synthetic restoration

Use private independently retained backup storage. The initial operating policy is a daily backup with seven-day snapshot retention, fourteen-day noncontent log retention and an active-purge target of twenty-four hours. Configure those schedules/storage lifecycles in the operator environment; the CLI does not install a scheduler or prune arbitrary backup directories. The proposed twenty-four-hour recovery point and four-hour recovery time remain targets until a timed staging exercise proves them.

Choose a new private directory in `RR_BACKUP_DIRECTORY` for each backup:

```sh
umask 077
uv run python -m round_robin.ops backup "$RR_BACKUP_DIRECTORY"
```

The backup uses a consistent PostgreSQL snapshot and includes referenced export and optional native/visual assets with hashes. It refuses to overwrite an existing backup. Keep the current deletion manifest independently available after the snapshot; restoring only the old manifest would resurrect later deletions.

`restore-verify` deliberately accepts only a new synthetic SQLite `restore_test` file or an empty loopback PostgreSQL database whose name ends `_restore_test`. It refuses production/nonempty targets. Set `ROUND_ROBIN_RESTORE_TEST_DATABASE_URL` to that explicit disposable target and choose an empty artifact directory:

```sh
uv run python -m round_robin.ops restore-verify "$RR_BACKUP_DIRECTORY" --target-artifacts "$RR_RESTORE_ARTIFACT_DIRECTORY"
```

The restore migrates the empty target, persistently closes reads/dispatch/spending before importing content, verifies asset hashes, reapplies the complete current deletion manifest, revokes restored sessions, advances the deployment epoch and quarantines old active work. Authorized unresolved requests remain unknown. Failure leaves the target closed. There is no automatic restoration activation or paid-work replay; a production cutover needs its own reviewed reconciliation and staging evidence.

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
| `ROUND_ROBIN_COMMAND_HASH_KEY` | A persistent private key of at least thirty-two characters, shared across compatible restarts. It also seals every saved report and committed contribution: the API, workers and migrations must all see the same value, and changing it makes every saved report unreadable (`seal_key_changed` in the log) until the old key is restored. No command re-seals saved records under a new key yet, so keep the key ([ADR 0012](adr/0012-a-saved-report-is-sealed-at-publication-and-read-as-published.md)) |
| `ROUND_ROBIN_HOSTED_QUOTAS_CONFIGURED=1` | Operator-reviewed queue, storage, export and spending quotas |
| `ROUND_ROBIN_PRIVATE_STORAGE_CONFIGURED=1` | Private artifact/database/broker storage and access boundaries |
| `ROUND_ROBIN_RETENTION_CONFIGURED=1` | Disclosed retention, independent deletion manifest and backup policy |

Build the web application with an empty `NEXT_PUBLIC_ROUND_ROBIN_API_URL` for relative same-origin requests. The reverse proxy must terminate TLS, route `/api` and `/auth` privately to FastAPI, pass SSE without buffering and preserve cancellation/session disconnect behavior. Keep PostgreSQL/Redis private and authenticated. The Compose credentials are local development settings.

Authlib handles authorization code, PKCE, state and nonce verification. Login state and session records are stored server-side; browser cookies contain opaque tokens. Session cookies are Secure/HttpOnly/SameSite=Lax. Sessions expire after thirty idle minutes or twelve absolute hours. Commands require the session CSRF token and allowed origin; revocation is checked at protected command/read and SSE heartbeat boundaries. Provider credentials and funding remain operator-owned.

Verify two real staging identities across routes, streams, source downloads and exports, session expiry/logout/CSRF, private storage, quotas, proxy behavior, deletion and timed restore. Automated local identity tests are supporting implementation evidence; they do not establish a hosted staging pass.

## Optional raster and native outputs

`ROUND_ROBIN_VISUAL_ENABLED=1` opens the optional visual workspace. Live generation/editing/vision additionally requires `ROUND_ROBIN_PAID_ACCESS=1` and a validated `ROUND_ROBIN_IMAGE_CONFIG_FILE`. Inspect [ImageProviderConfiguration](../backend/src/round_robin/providers/images.py) for the authoritative schema. It binds actual generator/critic models, capabilities, conservative whole-request image/vision bounds, reasoning exposure, expiry and owner/deployment caps. Two distinct actual critics outside the generator are required for complete generated-image review. Keys remain server-side.

Use the same explicit `spend-lock --unlock --owner ...` workflow. Image-only funding is supported; if text and image files are both configured, their lower aggregate caps apply. Image funding does not authorize a user session or start inference by itself.

Image tasks use an isolated broker namespace and long-call worker:

```sh
export ROUND_ROBIN_IMAGE_BROKER_URL=redis://127.0.0.1:56379/1
uv run celery -A round_robin.worker.image_tasks:image_app worker --concurrency=1 --pool=prefork --loglevel=WARNING -Q round_robin_images
```

Do not use the ordinary worker broker database for this worker. The image worker has a 630-second soft limit, 660-second hard limit, 900-second broker visibility, 720-second lease and ten-second heartbeat. OpenAI Images support is synchronous; no unsupported job lookup/cancellation endpoint is assumed. Valid pixels can still have unknown final billing.

Image calls never hold text capacity: text meetings run beside them, and the image worker waits for text calls instead. When a meeting is deleted while one of its image or critique calls is in flight, or after a lost worker left one unknown, the deletion keeps that operation as a tombstone without its kind or lease. It blocks new image work for at most one 720-second lease after its call was authorized, and never touches text meetings. Its unknown cost stays in the ledger for `usage-reconcile` ([ADR 0005](adr/0005-text-capacity-is-text-work-and-every-hold-is-bounded.md)).

Optional design controls cap V1–V3, four image submissions, twenty-four shared inference calls, bounded polling and 1,800 active seconds. Demand, independent review and human improvement/regression evaluation remain required before a visual release.

Structured diagrams additionally require `ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED=1`. They accept bounded typed nodes/relationships rather than executable SVG input.

### Isolated native interfaces

Build the local renderer explicitly. The Dockerfile pins the official Playwright base digest and package version:

```sh
docker build --pull=false -f scripts/native-renderer.Dockerfile -t round-robin-native-renderer:local .
export ROUND_ROBIN_NATIVE_INTERFACE_ENABLED=1
export ROUND_ROBIN_NATIVE_RENDERER_IMAGE=round-robin-native-renderer:local
```

The renderer is closed by default and never pulls an image during a render. It inspects the configured local image and executes its immutable image ID. HTML is sent as JSON over Docker stdin, with no host mounts, operator environment, cookies or source files exposed to the container.

Each invocation runs nonroot with network disabled, a read-only filesystem, all capabilities dropped, no-new-privileges, 512 MiB memory, 128 PIDs, one CPU and a limited 128 MiB `/tmp`. Browser service workers and external requests/WebSockets are blocked. Chromium's process sandbox is disabled inside this container; the Docker boundary provides the execution isolation.

The renderer accepts at most 128 KiB HTML, sixteen megapixels, twenty allowlisted click/fill/press actions, a twenty-second browser deadline and a twenty-five-second host process deadline. The complete serialized renderer packet is bounded at 160 KiB; the API's 128 KiB JSON body limit can impose a lower source allowance. Timeout cleanup targets only that invocation's generated UUID container. Screenshots and return JSON are bounded.

Saved provenance includes the exact source SHA, Docker image ID, Playwright/browser versions, renderer/configuration hash, raw and canonical screenshot hashes, viewport, declared assertions and blocked-request hashes. Appearance and passing declared assertions do not establish complete functionality, accessibility or engineering correctness. Downloadable HTML remains an attachment; execution belongs only in the isolated renderer.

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
uv run python scripts/verify.py --services --native
```

The service lane creates disposable schemas/queues and generated restore-test databases, runs actual workers/dispatcher and browser journeys, and removes only resources it created. The native lane requires the explicitly built renderer image. The combined record is written to `.local/evidence/implementation-checks.json` by default and retains command outcomes and sanitized diagnostics.

For the complete audit profile, use the same disposable services and renderer, leave ports 3000 and 8000 free, and run:

```sh
pnpm audit:full
```

Each invocation requires a new output directory and exclusively owns fresh coverage captures. To choose a location, use `pnpm audit:full --output test-results/audit-unique-run`; an existing directory is rejected. The profile runs service/native verification, frontend unit and browser checks, source-instrumented frontend/native coverage and Python branch coverage, then requires **strictly greater than 95% line and branch coverage in every service group**. Python groups are each backend package plus application, migrations, experiments and tooling; frontend and native renderer are separate groups. Aggregate repository coverage cannot hide a failing group. The frontend source checker also requires its aggregate statement and function coverage to exceed 95%.

The gate binds production sources and verification inputs to the captured manifest, rejects changed/missing source or mismatched captures, and includes unexecuted current production files in the denominator. Only nonexecutable Protocol declarations may use the existing Python omission. A successful subprocess exit without affirmative final verification and coverage records is insufficient. Inspect `audit-checks.json`, `checks.json`, `service-coverage.json`, source manifests and per-step logs in the invocation directory. The [services CI job](../.github/workflows/verification.yml) runs this same full profile with PostgreSQL, Redis and the built renderer; the offline CI lane remains separate.

The [fresh audit report](evidence/exhaustive-audit/REPORT.md) records the final invocation and its actual results. Coverage measures exercised code, not the absence of vulnerabilities or every concurrency ordering. The local audit also demonstrated that Docker VM disk exhaustion can stop PostgreSQL: check available VM space before building comparison images, preserve database volumes, and remove only identified disposable artifacts when recovering. Do not use a global prune as a substitute for identifying ownership.

The native renderer now uses a minimal, pinned Ubuntu 26.04 runtime with the exact Node and Chromium binaries from the supported pinned Playwright image. The [container security record](evidence/exhaustive-audit/container-security.md) identifies the immutable tested image, binary hashes, current Chrome Beta provenance, and all unresolved OS advisories. At the recorded scan, 40 medium/low package matches across 27 CVEs had no vendor fixes. Runtime isolation mitigates impact; it does not clear those findings or authorize public native delivery. Rebuild, run actual native checks and rescan when vendor fixes become available.

| Surface | Reproducible checks |
| --- | --- |
| Draft/preflight/commands/history/typing | `backend/tests/test_api.py`, `test_application_contracts.py`, `test_provider_configuration.py` |
| Real PostgreSQL races and stale identity refresh | `backend/tests/integration/test_postgres_api.py` |
| Actual PostgreSQL backup/restore and deletion replay | `backend/tests/integration/test_postgres_restore.py` |
| Actual separate image queue, committed authorization, pixel critics and killed-worker uncertainty | `backend/tests/integration/test_image_processes.py` |
| Session isolation/expiry/CSRF and conservative recovery | `backend/tests/test_hosted.py`, `test_operations.py` |
| Actual pinned TLS, SNI/Host, certificate and deadline behavior | `backend/tests/test_fetcher_transport.py`, with `ROUND_ROBIN_TEST_ALLOW_LOOPBACK=1` |
| Actual sandboxed browser actions, network denial and timeout cleanup | `backend/tests/integration/test_native_renderer.py`, with `ROUND_ROBIN_TEST_NATIVE_RENDERER=1` |

Human discovery/comprehension, bounded funded provider comparisons, held-out quality, measured product economics and hosted staging remain separate evidence obligations. No command here contacts participants, sends messages, deploys a service or authorizes a paid evaluation batch merely by being documented.
