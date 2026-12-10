# Worker recovery and readiness

The text consumer previously gave up after three reconnects. A roughly
twelve-second refused-connection outage could exit the worker, after which the
local supervisor stopped every sibling. Starting a worker after broker recovery
did not test this failure.

The core consumer now retries indefinitely. Dispatch publication remains finite
and PostgreSQL retains work intentions. Runtime recovery preserves authorization,
execution fences, uncertain charges and the original active deadline. It grants
no new budget or paid send.

After successful local startup, the supervisor cleans an exited worker's owned
group and restarts only that worker with capped positive backoff. Essential
API/dispatcher/web failure and replacement-launch failure remain fatal. Shutdown
cancels pending replacement. Startup remains bounded and names its worker
explicitly, so another consumer cannot make that invocation appear ready.

PostgreSQL `/ready` checks existing database/storage authority first, releases the
database connection, then proves an active core consumer for the task queue and
optional destination. SQLite is the offline fixture and synthetic-restore
profile. `/health` and the pre-worker `config-check` keep their earlier roles.

Stock control inspection does not impose a total bound on DNS, publication or
reply collection. Its transient reply queue can also receive late replies after
cleanup. The readiness operation therefore runs in a short, isolated, owned
process. Credentials travel through stdin, output is discarded, and timeout
cleanup stops the owned group and waits for its child. A deferred reap retains
the child handle and blocks another probe until it is reaped. One probe per API process prevents
overlapping children. A custom control command acknowledges only the core app's
active queue and matching destination using a fixed-value, random-token Redis
key with atomic two-second expiry. No reply queue or durable task is created.

The consumer acknowledges through a separate connection to its already known
broker peer, preserving the original TLS hostname and stock certificate checks.
Finite I/O/retry options are established before Redis client initialization;
mutating the protocol afterward can conflict with redis-py's maintenance state.
Missing, malformed or expired proof is unavailable, without private connection
details, a durability gate or a spending lock. An unavailable broker can still
outlast a meeting's existing allowance; recovery does not extend it.

Behavior coverage includes a real worker already consuming before a twenty-second
owned Redis outage, same-process delivery afterward, exact readiness scope,
receipt expiry, repeated worker exits, backoff and shutdown races. All work is
simulated; these are availability checks rather than provider-quality evidence.
