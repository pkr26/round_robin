# ADR 0101: The kinds of time a test may write

- Status: accepted, 2026-12-22 (lane B, work item x-lead-test-flake-timing-2; IMPROVEMENT_PLAN 7.1 asks for a property test and a one-page ADR on the second occurrence of a defect class, here baselines B5, B6 and B6b). It closes no audit finding; its work item removes the cause of baselines B6 and B6b.
- Scope: the rules for the times that the tests under `backend/tests` and `frontend/tests` write, and the files and checks that implement them: `backend/tests/hang_guard.py`, `backend/tests/controlled_clock.py`, `frontend/vitest.config.mts`, `frontend/tests/setup.ts` and the checks below. The rules hold in the tests that the work item converted; the tests under "Not yet converted" keep shorter limits. The Playwright tests under `tests/e2e`, which drive separate server processes, are outside this scope.

## Context

The official gate runs the backend tests serially under coverage, and other runs may share the CPU. Three of its baseline failures, B5, B6 and B6b, were short limits that a busy machine reached. In B5, a 15 s limit covered a child process that needs about 5.5 s of CPU under coverage (`hang_guard.py`). In B6, `test_review_hosted_async.py` gave an unrelated `/health` request 0.5 s, through `asyncio.wait_for` and an elapsed-time check, as its stand-in for an order: `/health` answers while a login is held in its database work (first seen in gate 19b0dfae). In B6b, its twin in `test_health_responsiveness_regressions.py` gave `/health` 0.5 s while the only worker thread was busy (first seen in gate 940f9411). At commit d9351a7, under the gate's coverage with 60 busy processes on 15 cores, the B6 test failed 18 of 200 cases in one run (load average 73 at its end) and 76 of 200 in another (116 at its end), and the B6b test 2 of 8 (146 at the end of that run), each with `TimeoutError`. With 60 busy processes again, right after the first of those runs, a version of the B6 test that asserts the order passed 200 of 200. The work item's first round made the opposite mistake: in making two DNS tests whose subject is a deadline robust to load, it lost part of what they checked. One no longer caught a caller that outlived its deadline, and the other no longer caught a wait cut short.

## Decision

A time that a test writes must be either data, which no wait and no reading of the real clock uses (a value that a fake stores, or that the product reads only against a clock the test controls), or one of these:

1. A hang guard, a limit that is there only to stop a hang: `HANG_GUARD_SECONDS` (120 s) or more, also as a deadline or an expiry that the test sets that far ahead, or 30 s in two places: `FETCH_GUARD_SECONDS`, where `research/fetcher.py` refuses a longer deadline, and a frontend wait, whose limit must end before Vitest's 120 s test limit so that the wait can fail with its own message first.
2. An order instead of a speed: a test that must show that one thing happens while another is still blocked asserts that order.
3. A deadline, or a time the product computes from the clock, that is itself under test, checked in a way a slow machine cannot fail: on a clock the test controls (`controlled_clock.py`'s for a function that waits, a stopped or held clock for one that only reads the time), by an order of readings (the TLS drip test in `test_fetcher_transport.py`), or within a bound measured after the read (`assert_within_lease` in `test_proposal_cutoff.py`).
4. A check that a slow machine can only make pass: a wait that must run out (`assert not event.wait(N)` on a `threading.Event`), a lower bound on an elapsed time, or a deadline that the test lets run out, such as an expiry or a moment that the test sets in the past.
5. An interval, or a time of the scenario, that no check compares with the clock: the interval of a poll, the gap of a drip, a race widener, how long a competing writer holds a lock.

A limit on an application child process follows B5's rule in `hang_guard.py` instead, with the exceptions that rule names.

In the frontend, Vitest's shared test and hook limits (`frontend/vitest.config.mts`) are 120 s, and Testing Library's shared limit for `findBy` and `waitFor` (`asyncUtilTimeout`, `frontend/tests/setup.ts`) is 30 s. A call may set its own limit: the two `vi.waitFor` calls in `frontend/tests/api-client.test.ts`, which Testing Library's limit does not reach, set 30 s, and the seven `findByRole` calls under "Not yet converted" set 3 s.

## What holds the rules

- `test_child_process_hang_guards.py` (B5) checks the limits on application child processes in the modules and forms its docstring names.
- `test_in_process_hang_guards.py` checks the tests that its tables GUARDED and DEADLINES list, as its docstring states. The other tests the work item converted, among them the lease bounds, the stopped and held clocks and the TLS drip test, follow these rules by review, as a test added later must; those under "Not yet converted" do not yet.
- `test_controlled_clock.py` holds each behaviour that the texts of `controlled_clock.py` state, and `test_in_process_hang_guards.py` each behaviour that its own texts state, by the rules of `backend/tests/council/documented.py`. The class test of `test_controlled_clock.py` runs a small caller through each way to miss a deadline that its MISSES lists.
- The last test of `frontend/tests/entrypoints.test.tsx` pins the frontend's shared limits.

## Not yet converted

The work item's sweep of 2026-12-22 left these with shorter limits, by owner:

- lane A's test paths, among them `backend/tests/providers/`, `backend/tests/register/`, `backend/tests/tier0/` and `backend/tests/integration/test_council_tables_postgres.py`: a sweep after lane B's merge with lane A;
- the tests of the visual, image and native subsystem, among them `integration/test_image_processes.py`, `integration/test_image_total_deadline.py` and `integration/test_native_renderer.py`: to be removed with that subsystem under owner decision D2;
- `integration/test_provider_transport.py`: work item rd-11-gateway-adapters, which is to replace the HTTP provider it drives;
- waits on child processes outside B5's rule (a child that does not import the application, or a wait for a child to exit after a signal) and on a separate server process, as in `integration/test_worker_processes.py`, `test_exhaustive_audit_runner.py`, `test_audit_fix_boundaries.py`, `test_process_shutdown.py` and `integration/test_broker_recovery.py`: follow-up F5 of this work item, in the programme's lane-B follow-up list;
- the seven `findByRole` calls with `{ timeout: 3000 }` in `frontend/tests/live-workspace.test.tsx` (finding frontend-tests-10, work item rd-43-retire-legacy-ui), and the 50 ms sleep of `settle()` in `frontend/tests/register/live-workspace.test.tsx` (work items x-session-ui01 and x-frontend-tests-7).

## Consequences

- A wait under a hang guard that never ends keeps its test from failing until the guard runs out: 120 s or more, or 30 s at the fetcher's maximum and for a frontend wait.
- The controlled clock sees only its module's `time` and `threading` names and the stand-in, as its docstring states. A wait made another way, such as through `__import__("time")`, is outside its view, and the class test pins that limit. `assert_each_wait_was_what_was_left` compares each limit exactly with what was left.
