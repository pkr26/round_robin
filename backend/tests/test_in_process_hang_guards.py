"""Two checks of the tests that this module's tables list: those of GUARDED write no short in-process limit in the forms
below, and those of DEADLINES call ControlledClock() and make none of the three clock calls below
(backend/tests/hang_guard.py, docs/adr/0101).

A call named `f` is one written as `f(...)` or `<x>.f(...)`, and a number is an int or a float, not a bool, written in
place with any number of signs. For each test function, fixture, class or method that GUARDED lists, the first check
reads its source, together with the functions and classes defined inside it, and reports every number in one of these
forms whose limit is below HANG_GUARD_SECONDS, the limit being the number itself unless its form says otherwise:
- the value of a keyword argument of a call, or of an entry written as `<key>: <value>` in a dict or a dict
  comprehension, whose key is a string literal, not an f-string, named `timeout` or ending in `_timeout`;
- the number N of an assignment written as `<x>.<name> = N`, alone or in a chain, whose attribute is named `timeout`
  or ends in `_timeout`;
- an argument of a call named in LIMITS, written at a position or under a keyword that LIMITS gives for that name;
- the number added to a call written as `time.monotonic()`, `time.time()` or `time.perf_counter()`: a deadline;
- a number that a comparison operator compares with a difference whose left operand is one of those calls: an
  elapsed-time limit;
- the interval of a call named `sleep`, written at a position or under a keyword that INTERVAL gives, anywhere inside
  a `for` or `async for` statement over a call named `range` whose one to three arguments are numbers that are ints: a
  polling budget, whose limit is the loop's count times that interval, computed exactly, or 0 for a loop that never
  runs, reported for each such interval and loop.
It leaves alone a call named `wait` when the test of an `assert` statement is `not` followed by that call, as in
`assert not x.wait(N)`, and everything inside that call. The first check reads nothing outside these forms, such as a
limit held in a name or built at run time, or a sleep outside such a `for` statement, as in a `while` loop or a
comprehension. For each test that DEADLINES lists, the second check fails unless the test calls
ControlledClock() (backend/tests/controlled_clock.py) and makes none of those three calls. Neither check reads a test
that its table does not list. A name that a table lists but its file does not define fails the check, and each check
raises the error of ast.parse for source it refuses, such as source with a NUL (SyntaxError) or a lone surrogate
(UnicodeEncodeError). The frontend's shared limits are pinned by the last test of frontend/tests/entrypoints.test.tsx.
"""
import ast
from fractions import Fraction
import importlib
import inspect
import math
from pathlib import Path
import socket
import sys

import pytest

from backend.tests.council.documented import Behaviour as B, pins, problems
from backend.tests.hang_guard import FETCH_GUARD_SECONDS, HANG_GUARD_SECONDS

TESTS = Path(__file__).resolve().parent

#: The tests, fixtures, classes and methods that the first check reads, as "<file under backend/tests>::<name>", a method
#: as "<class>.<method>". x-lead-test-flake-timing-2 converted limits in each of them (baseline B6).
GUARDED = (
    "test_review_hosted_async.py::test_login_database_wait_never_stops_an_unrelated_asgi_request",
    "test_health_responsiveness_regressions.py::test_unconfigured_health_remains_available_when_workers_are_busy",
    "test_health_responsiveness_regressions.py::test_configured_health_checks_provider_off_the_event_loop",
    "test_deep_api.py::test_sse_database_reads_do_not_block_other_async_requests",
    "test_runtime_audit.py::test_stalled_dns_does_not_outlive_the_callers_deadline",
    "test_run_isolation.py::test_a_pass_with_work_waits_for_another_sqlite_writer_and_an_idle_pass_takes_no_write_lock",
    "test_audit_evidence_security.py::test_manifest_reader_waits_for_a_fsynced_whole_append",
    "test_audit_fix_boundaries.py::test_fifteen_concurrent_export_downloads_release_initial_connections",
    "test_deep_evidence_boundaries.py::test_concurrent_first_logins_create_one_owner_and_two_usable_sessions",
    "test_deep_evidence_dns_cli.py::test_production_public_dns_wrapper_and_default_target_resolver_return_public_answers",
    "test_deep_evidence_dns_cli.py::test_default_production_dns_wrapper_rejects_mixed_public_private_answers",
    "test_deep_evidence_dns_cli.py::test_redirect_rebinding_through_production_dns_guard_never_dispatches_private_address",
    "test_deep_evidence_dns_cli.py::test_production_dns_worker_exceptions_are_bounded_and_sanitized",
    "test_deep_evidence_dns_cli.py::test_slow_dns_threads_hold_capacity_until_the_native_resolver_finishes",
    "test_deep_evidence_dns_cli.py::test_failed_dns_thread_start_releases_capacity_and_reports_unavailable",
    "test_mutation_dns_deadline.py::test_dns_worker_can_finish_within_deadline_and_is_daemon",
    "test_policy_creation_race_regressions.py::test_concurrent_sqlite_first_operator_policy_creation_is_idempotent",
    "test_policy_dialects.py::policy_engine",
    "test_policy_dialects.py::test_concurrent_initial_policy_creation_succeeds",
    "test_review_backup_retention.py::test_backup_waits_for_retention_file_deletion_and_database_commit",
    "test_review_operations_fixes.py::test_backup_and_legal_delete_cleanup_share_one_consistent_artifact_snapshot",
    "test_runtime_regressions.py::test_proposal_reserve_denial_does_not_fence_other_in_flight_proposals",
    "test_proposal_cutoff.py::Held.generate",
    "test_proposal_cutoff.py::Flight",
    "test_proposal_cutoff.py::Clocked.generate",
    "test_proposal_cutoff.py::Simulation.release",
    "test_proposal_cutoff.py::test_randomized_simulated_meetings_never_skip_an_authorized_step",
    "test_fetcher_transport.py::tls_server",
    "test_fetcher_transport.py::test_real_tls_preserves_pinned_ip_sni_host_and_connection_close_body",
    "test_fetcher_transport.py::test_real_tls_untrusted_certificate_has_no_insecure_fallback",
    "test_fetcher_transport.py::test_real_tls_hostname_mismatch_has_no_insecure_fallback",
    "test_offline_boundary.py::test_explicit_loopback_opt_in_allows_only_disposable_local_service",
    "test_exhaustive_runtime_provider_boundaries.py::test_dns_capacity_timeout_empty_resolution_and_tcp_fallback_are_bounded",
    "test_provider_dns_mutation_regressions.py::test_successful_dns_preserves_host_port_protocol_and_unique_address_order",
    "test_provider_dns_mutation_regressions.py::test_dns_worker_is_daemon_so_stalled_resolution_cannot_hold_process_open",
    "integration/test_exhaustive_postgres.py::test_export_deployment_capacity_is_atomic_across_six_owners",
    "integration/test_exhaustive_postgres.py::test_concurrent_active_parent_replacement_commits_one_child_and_preserves_original_exposure",
    "integration/test_review_command_races.py::test_original_command_and_abandon_have_exactly_one_durable_winner",
    "test_deep_runtime.py::test_dns_thread_start_failure_releases_bounded_capacity",
    "test_exhaustive_runtime_provider_boundaries.py::test_transport_partial_write_failures_are_typed_and_safe",
    "test_ledger_periods.py::test_the_deadline_transport_reports_every_connection_phase_failure_as_a_connect_error",
)
#: The tests that the second check reads, as "<file under backend/tests>::<name>": those whose subject is a product
#: function's deadline that x-lead-test-flake-timing-2 moved onto a ControlledClock (backend/tests/controlled_clock.py).
DEADLINES = (
    "test_runtime_audit.py::test_stalled_dns_does_not_outlive_the_callers_deadline",
    "test_mutation_dns_deadline.py::test_dns_worker_can_finish_within_deadline_and_is_daemon",
    "test_provider_dns_mutation_regressions.py::test_dns_capacity_wait_uses_the_remaining_request_deadline",
)
#: For each call name, the arguments that hold the time in the calls that SIGNATURES lists for it, each as (its position
#: from 0 in a call that does not write self, and its keyword, or None for one that takes no keyword).
LIMITS = {"join": ((0, "timeout"),), "result": ((0, "timeout"),), "exception": ((0, "timeout"),), "settimeout": ((0, None),),
          "Timer": ((0, "interval"),), "wait": ((0, "timeout"), (1, "timeout")), "wait_for": ((1, "timeout"),),
          "acquire": ((1, "timeout"),), "create_connection": ((1, "timeout"),), "Barrier": ((2, "timeout"),)}
#: For a call named sleep, the arguments that hold its interval in the calls that SIGNATURES lists for it, each as (its
#: position from 0 in a call that does not write self, and its keyword, or None for one that takes no keyword).
INTERVAL = {"sleep": ((0, "delay"), (0, None))}
#: For each name of LIMITS and INTERVAL, calls of that name in Python's standard library, each as (its module, its name
#: there, and its parameter that holds the time).
SIGNATURES = {"join": [("threading", "Thread.join", "timeout")], "result": [("concurrent.futures._base", "Future.result", "timeout")],
              "exception": [("concurrent.futures._base", "Future.exception", "timeout")],
              "settimeout": [("socket", "socket.settimeout", "value")], "Timer": [("threading", "Timer.__init__", "interval")],
              "wait": [("threading", "Event.wait", "timeout"), ("concurrent.futures._base", "wait", "timeout")],
              "wait_for": [("asyncio.tasks", "wait_for", "timeout")], "acquire": [("threading", "Semaphore.acquire", "timeout")],
              "create_connection": [("socket", "create_connection", "timeout")], "Barrier": [("threading", "Barrier.__init__", "timeout")],
              "sleep": [("asyncio.tasks", "sleep", "delay"), ("time", "sleep", "secs")]}
CLOCKS = {"monotonic", "time", "perf_counter"}
DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

KEY = "test_in_process_hang_guards"
TITLES = [
    (KEY, "The frontend's shared limits are pinned by the last test of frontend/tests/entrypoints.test.tsx."),
    (f"{KEY}.GUARDED", 'The tests, fixtures, classes and methods that the first check reads, as "<file under backend/tests>::<name>", a '
                       'method as "<class>.<method>". x-lead-test-flake-timing-2 converted limits in each of them (baseline B6).'),
    (f"{KEY}.DEADLINES", 'The tests that the second check reads, as "<file under backend/tests>::<name>": those whose subject is a '
                         "product function's deadline that x-lead-test-flake-timing-2 moved onto a ControlledClock "
                         "(backend/tests/controlled_clock.py)."),
    (f"{KEY}.CASES", "(source, the name to read in it, and what short_limits must return or the type of the error it must raise)."),
    (f"{KEY}.BEHAVIOURS", "Each behaviour that the docstrings and ``#:`` comments of this module state, by name."),
    (f"{KEY}.SIGNATURES", "For each name of LIMITS and INTERVAL, calls of that name in Python's standard library, each as (its module, "
                          "its name there, and its parameter that holds the time)."),
    (f"{KEY}.short_limits", "Every short limit of the forms in the module docstring inside the function, class or method `name` of "
                            "`source`."),
]
#: Each behaviour that the docstrings and ``#:`` comments of this module state, by name.
BEHAVIOURS = {
    "two-checks": B(KEY, "Two checks of the tests that this module's tables list: those of GUARDED write no short in-process limit in the "
                         "forms below, and those of DEADLINES call ControlledClock() and make none of the three clock calls below "
                         "(backend/tests/hang_guard.py, docs/adr/0101).", f"{KEY}.short_limits"),
    "named": B(KEY, "A call named `f` is one written as `f(...)` or `<x>.f(...)`,", f"{KEY}._called"),
    "number-word": B(KEY, "and a number is an int or a float, not a bool, written in place with any number of signs.", f"{KEY}._number"),
    "reads": B(KEY, "For each test function, fixture, class or method that GUARDED lists, the first check reads its source, together "
                    "with the functions and classes defined inside it,", f"{KEY}._definition"),
    "numbers": B(KEY, "and reports every number in one of these forms whose limit is below HANG_GUARD_SECONDS, the limit being the number "
                      "itself unless its form says otherwise:", f"{KEY}._short"),
    "keyword": B(KEY, "- the value of a keyword argument of a call, or of an entry written as `<key>: <value>` in a dict or a dict "
                      "comprehension, whose key is a string literal, not an f-string, named `timeout` or ending in `_timeout`;",
                 f"{KEY}._limit_name"),
    "attribute": B(KEY, "- the number N of an assignment written as `<x>.<name> = N`, alone or in a chain, whose attribute is named "
                        "`timeout` or ends in `_timeout`;", f"{KEY}.short_limits"),
    "limits-form": B(KEY, "- an argument of a call named in LIMITS, written at a position or under a keyword that LIMITS gives for that "
                          "name;", f"{KEY}._arguments"),
    "deadline": B(KEY, "- the number added to a call written as `time.monotonic()`, `time.time()` or `time.perf_counter()`: a deadline;",
                  f"{KEY}._clock"),
    "elapsed": B(KEY, "- a number that a comparison operator compares with a difference whose left operand is one of those calls: an "
                      "elapsed-time limit;", f"{KEY}._elapsed"),
    "polling": B(KEY, "- the interval of a call named `sleep`, written at a position or under a keyword that INTERVAL gives, anywhere "
                      "inside a `for` or `async for` statement over a call named `range` whose one to three arguments are numbers that are "
                      "ints: a polling budget, whose limit is the loop's count times that interval, computed exactly, or 0 for a loop that "
                      "never runs, reported for each such interval and loop.", f"{KEY}._polled"),
    "negated": B(KEY, "It leaves alone a call named `wait` when the test of an `assert` statement is `not` followed by that call, as in "
                      "`assert not x.wait(N)`, and everything inside that call.", f"{KEY}.short_limits"),
    "unread": B(KEY, "The first check reads nothing outside these forms, such as a limit held in a name or built at run time, or a sleep "
                     "outside such a `for` statement, as in a `while` loop or a comprehension.", f"{KEY}._number"),
    "deadlines-check": B(KEY, "For each test that DEADLINES lists, the second check fails unless the test calls ControlledClock() "
                              "(backend/tests/controlled_clock.py) and makes none of those three calls.", f"{KEY}.on_the_controlled_clock"),
    "untabled": B(KEY, "Neither check reads a test that its table does not list.", f"{KEY}.listed_once"),
    "undefined": B(KEY, "A name that a table lists but its file does not define fails the check,", f"{KEY}._definition"),
    "parse-errors": B(KEY, "and each check raises the error of ast.parse for source it refuses, such as source with a NUL (SyntaxError) "
                           "or a lone surrogate (UnicodeEncodeError).", f"{KEY}._definition"),
    "limits": B(f"{KEY}.LIMITS", "For each call name, the arguments that hold the time in the calls that SIGNATURES lists for it, each as "
                                 "(its position from 0 in a call that does not write self, and its keyword, or None for one that takes no "
                                 "keyword).", f"{KEY}.LIMITS"),
    "interval": B(f"{KEY}.INTERVAL", "For a call named sleep, the arguments that hold its interval in the calls that SIGNATURES lists for "
                                     "it, each as (its position from 0 in a call that does not write self, and its keyword, or None for one "
                                     "that takes no keyword).", f"{KEY}.INTERVAL"),
    "arguments": B(f"{KEY}._arguments", "Each argument of `call` written at a position, or under a keyword, that `table` gives for the "
                                        "call's name, with its keyword, or None for one written at its position.", f"{KEY}._arguments"),
    "number": B(f"{KEY}._number", "An int or float written in place, with any number of signs; never a bool or an expression. Else None.",
                f"{KEY}._number"),
    "iterations": B(f"{KEY}._iterations", "How many numbers a call of range() whose one to three arguments are numbers that are ints "
                                          "gives, 0 when its step is 0, else None.", f"{KEY}._iterations"),
    "polled": B(f"{KEY}._polled", "Whether the loop's count times the interval, computed exactly, is below HANG_GUARD_SECONDS, a loop that "
                                  "never runs taking no time.", f"{KEY}._polled"),
    "clock-call": B(f"{KEY}.on_the_controlled_clock", "Whether the function, class or method `name` of `source` calls ControlledClock() and "
                                                      "makes none of the three calls of the module docstring.", f"{KEY}.on_the_controlled_clock"),
    "listed-once": B(f"{KEY}.listed_once", "Each entry of the table as (its file under backend/tests, its name); an entry listed twice fails.",
                     f"{KEY}.listed_once"),
    "fetch-guard": B(f"{KEY}.test_the_fetch_guard_is_the_longest_deadline_public_addresses_and_collect_source_accept",
                     "public_addresses and collect_source take a deadline of FETCH_GUARD_SECONDS and refuse the next float above it, "
                     "and collect_source's refusal consumes no page of its allowance.", f"{KEY}.FETCH_GUARD_SECONDS"),
}


def _number(node):
    """An int or float written in place, with any number of signs; never a bool or an expression. Else None."""
    sign = 1
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        sign, node = (-sign if isinstance(node.op, ast.USub) else sign), node.operand
    return sign * node.value if isinstance(node, ast.Constant) and type(node.value) in (int, float) else None


def _short(node) -> bool:
    value = _number(node)
    return value is not None and value < HANG_GUARD_SECONDS


def _limit_name(name) -> bool:
    return isinstance(name, str) and (name == "timeout" or name.endswith("_timeout"))


def _called(function):
    return function.attr if isinstance(function, ast.Attribute) else function.id if isinstance(function, ast.Name) else None


def _clock(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in CLOCKS
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "time" and not node.args and not node.keywords)


def _arguments(call, table):
    """Each argument of `call` written at a position, or under a keyword, that `table` gives for the call's name, with its
    keyword, or None for one written at its position."""
    found = {}
    for position, keyword in table.get(_called(call.func), ()):
        if position < len(call.args):
            found.setdefault(id(call.args[position]), (call.args[position], None))
        for item in call.keywords:
            if keyword is not None and item.arg == keyword:
                found.setdefault(id(item.value), (item.value, item.arg))
    return list(found.values())


def _elapsed(node) -> bool:
    return isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub) and _clock(node.left)


def _iterations(call):
    """How many numbers a call of range() whose one to three arguments are numbers that are ints gives, 0 when its step
    is 0, else None."""
    values = [_number(argument) for argument in call.args]
    if call.keywords or not 1 <= len(values) <= 3 or any(type(value) is not int for value in values):
        return None
    start, stop, step = (0, values[0], 1) if len(values) == 1 else (*values, 1)[:3]
    return 0 if step == 0 else max(0, -((start - stop) // step))


def _polled(iterations: int, interval) -> bool:
    """Whether the loop's count times the interval, computed exactly, is below HANG_GUARD_SECONDS, a loop that never runs
    taking no time."""
    # Fraction keeps the product exact and a huge count from overflowing; an infinite interval has no Fraction.
    if iterations == 0 or interval == -math.inf:
        return True
    return math.isfinite(interval) and Fraction(iterations) * Fraction(interval) < HANG_GUARD_SECONDS


def _definition(source: str, name: str):
    target = ast.parse(source)
    for part in name.split("."):
        target = next((node for node in ast.iter_child_nodes(target) if isinstance(node, DEFINITIONS) and node.name == part), None)
        assert target is not None, f"{name} is not defined"
    return target


def on_the_controlled_clock(source: str, name: str) -> bool:
    """Whether the function, class or method `name` of `source` calls ControlledClock() and makes none of the three calls
    of the module docstring."""
    nodes = list(ast.walk(_definition(source, name)))
    return (any(isinstance(node, ast.Call) and _called(node.func) == "ControlledClock" for node in nodes)
            and not any(_clock(node) for node in nodes))


def short_limits(source: str, name: str) -> list[str]:
    """Every short limit of the forms in the module docstring inside the function, class or method `name` of `source`."""
    nodes = list(ast.walk(_definition(source, name)))
    alone = {id(inner) for node in nodes if isinstance(node, ast.Assert) and isinstance(node.test, ast.UnaryOp)
             and isinstance(node.test.op, ast.Not) and isinstance(node.test.operand, ast.Call) and _called(node.test.operand.func) == "wait"
             for inner in ast.walk(node.test.operand)}
    found = {}  # Each limit once, keyed by the node that holds it, and a polling budget by its loop and its interval, as (line, what).
    for node in (node for node in nodes if id(node) not in alone):
        if isinstance(node, ast.Call):
            called = _called(node.func)
            for keyword in node.keywords:
                if _limit_name(keyword.arg) and _short(keyword.value):
                    found.setdefault(id(keyword.value), (node.lineno, f"{called}({keyword.arg}={_number(keyword.value)})"))
            for value, keyword in _arguments(node, LIMITS):
                if _short(value):
                    found.setdefault(id(value), (node.lineno, f"{called}({keyword + '=' if keyword else ''}{_number(value)})"))
        elif isinstance(node, (ast.Dict, ast.DictComp)):
            for key, value in zip(node.keys, node.values) if isinstance(node, ast.Dict) else [(node.key, node.value)]:
                if isinstance(key, ast.Constant) and _limit_name(key.value) and _short(value):
                    found.setdefault(id(value), (node.lineno, f"{{{key.value!r}: {_number(value)}}}"))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and _limit_name(target.attr) and _short(node.value):
                    found.setdefault(id(target), (node.lineno, f".{target.attr} = {_number(node.value)}"))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and (_clock(node.left) or _clock(node.right)):
            other = node.right if _clock(node.left) else node.left
            if _short(other):
                found.setdefault(id(other), (node.lineno, f"clock + {_number(other)}"))
        elif isinstance(node, ast.Compare):
            sides = [node.left, *node.comparators]
            for left, right in zip(sides, sides[1:]):  # each pair that one comparison operator compares
                for number, other in ((left, right), (right, left)):
                    if _short(number) and _elapsed(other):
                        found.setdefault(id(number), (node.lineno, f"elapsed compared with {_number(number)}"))
        elif isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(node.iter, ast.Call) and _called(node.iter.func) == "range":
            iterations = _iterations(node.iter)
            calls = [call for call in ast.walk(node) if isinstance(call, ast.Call) and id(call) not in alone]
            for value, _ in (argument for call in calls for argument in _arguments(call, INTERVAL)):
                interval = _number(value)
                if iterations is not None and interval is not None and _polled(iterations, interval):
                    found[(id(node), id(value))] = (node.lineno, f"range({iterations}) polls sleeping {interval}")
    return [f"{line} {what}" for line, what in sorted(found.values(), key=lambda item: item[0])]


def listed_once(entries: tuple[str, ...], table: str) -> list[tuple[str, str]]:
    """Each entry of the table as (its file under backend/tests, its name); an entry listed twice fails."""
    assert len(set(entries)) == len(entries), f"{table} lists an entry twice"
    return [tuple(entry.split("::")) for entry in entries]


@pins("two-checks", "untabled")
def test_each_guarded_test_writes_no_short_limit_in_a_form_the_first_check_reads():
    found = []
    for path, name in listed_once(GUARDED, "GUARDED"):
        found += [f"{path}::{name}:{item}" for item in short_limits((TESTS / path).read_text(encoding="utf-8"), name)]
    assert not found, "Use HANG_GUARD_SECONDS (backend/tests/hang_guard.py) for these in-process limits:\n" + "\n".join(found)
    # The tests of baselines B6 and B6b stay listed.
    assert {"test_review_hosted_async.py::test_login_database_wait_never_stops_an_unrelated_asgi_request",
            "test_health_responsiveness_regressions.py::test_unconfigured_health_remains_available_when_workers_are_busy"} <= set(GUARDED)


#: (source, the name to read in it, and what short_limits must return or the type of the error it must raise).
CASES = [
    ("def f():\n    assert release.wait(2)\n", "f", ["2 wait(2)"]),
    ("def f():\n    assert release.wait(HANG_GUARD_SECONDS)\n", "f", []),
    ("async def f():\n    await asyncio.wait_for(client.get('/health'), timeout=.5)\n", "f", ["2 wait_for(timeout=0.5)"]),
    ("async def f():\n    await asyncio.wait_for(task, 3)\n    done, _ = wait(futures, 5)\n", "f", ["2 wait_for(3)", "3 wait(5)"]),
    ("def f():\n    thread.join(timeout=2)\n    future.result(10)\n    future.exception(1)\n", "f",
     ["2 join(timeout=2)", "3 result(10)", "4 exception(1)"]),
    ("def f():\n    Barrier(2, timeout=5)\n    Barrier(2, None, 5)\n    semaphore.acquire(True, 1)\n", "f",
     ["2 Barrier(timeout=5)", "3 Barrier(5)", "4 acquire(1)"]),
    ("def f():\n    threading.Timer(5, release)\n    listener.settimeout(1)\n    socket.create_connection(address, 1)\n", "f",
     ["2 Timer(5)", "3 settimeout(1)", "4 create_connection(1)"]),
    ("def f():\n    validate_target(url, resolution_timeout=.5)\n    engine(connect_args={**base, 'timeout': 5, 'check_same_thread': False})\n", "f",
     ["2 validate_target(resolution_timeout=0.5)", "3 {'timeout': 5}"]),
    ("def f():\n    client(readtimeout=1, timeout_seconds=1, hold=.5)\n    options = {'readtimeout': 1, 7: 1}\n", "f", []),
    # A key that is a bytes literal or an f-string is not a string literal the check reads.
    ("def f():\n    options = {b'timeout': .5, f'timeout': .5, 'a' 'b_timeout': 1}\n", "f", ["2 {'ab_timeout': 1}"]),
    # An entry of a dict comprehension is read when its key is such a string literal, and not when its key is a name.
    ("def f():\n    options = {'timeout': .5 for _ in y}\n    other = {key: .5 for key in ['timeout']}\n", "f", ["2 {'timeout': 0.5}"]),
    # A keyword of a class definition is not a keyword argument of a call; one of a decorator's call is read.
    ("def f():\n    class Local(Base, timeout=5):\n        pass\n", "f", []),
    ("@mark(timeout=5)\ndef f():\n    pass\n", "f", ["1 mark(timeout=5)"]),
    # The keyword spelling of a LIMITS argument that is not `timeout`, and a `timeout=` read by two forms, reported once.
    ("def f():\n    threading.Timer(interval=5, function=release)\n    thread.join(timeout=2)\n", "f", ["2 Timer(interval=5)", "3 join(timeout=2)"]),
    # Not a keyword given through a dict, nor one that the call takes no keyword for.
    ("def f():\n    threading.Timer(**{'interval': 5})\n    listener.settimeout(value=1)\n", "f", []),
    # An attribute set by `<x>.<name> = N`, also in a chain; not a name, another attribute, a tuple, `+=`, a limit held in
    # a name, one at the guard, an annotated assignment or setattr().
    ("def f():\n    pool._timeout = .5\n    pool.timeout = 2\n    a.read_timeout = b.timeout = 1\n    pool._timeout = HANG\n"
     "    x.hold = .5\n    timeout = .5\n    pool._timeout, y = .5, 1\n    pool.timeout += 1\n    pool._timeout = 120\n"
     "    pool._timeout: float = .5\n    setattr(pool, '_timeout', .5)\n", "f",
     ["2 ._timeout = 0.5", "3 .timeout = 2", "4 .read_timeout = 1", "4 .timeout = 1"]),
    ("def f():\n    deadline = time.monotonic() + 30\n    other = 2 + time.perf_counter()\n    late = time.time() - 1\n"
     "    later = clock.monotonic() + 5\n", "f", ["2 clock + 30", "3 clock + 2"]),
    # A number added to the sum of a clock call and a number is not added to the call; `+=` is not read.
    ("def f():\n    deadline = time.monotonic() + 5 + 1\n    deadline += 5\n", "f", ["2 clock + 5"]),
    ("def f():\n    assert time.monotonic() - started < .5\n    assert .15 <= time.perf_counter() - began < 200\n", "f",
     ["2 elapsed compared with 0.5", "3 elapsed compared with 0.15"]),
    # In a chain, a number is read only where an operator compares it with the difference itself.
    ("def f():\n    assert 0 < x < time.monotonic() - began\n    assert .1 < time.monotonic() - began < .5 < y\n"
     "    assert time.monotonic() - began > x > .5\n", "f", ["3 elapsed compared with 0.1", "3 elapsed compared with 0.5"]),
    # Not read: a difference whose left operand is not one of the three clock calls, and a name or a call that holds a
    # difference.
    ("def f():\n    assert end - start < .5\n    assert began - time.monotonic() < .5\n    assert clock.monotonic() - began < .5\n"
     "    elapsed = time.monotonic() - began\n    assert elapsed < .5\n    assert time.monotonic() - began - 1 < .5\n"
     "    assert abs(time.monotonic() - began) < .5\n", "f", []),
    ("async def f():\n    for _ in range(100):\n        await asyncio.sleep(.005)\n", "f", ["2 range(100) polls sleeping 0.005"]),
    # The interval under its keyword (round 3's review); not under another keyword, nor at another position.
    ("async def f():\n    for _ in range(100):\n        await asyncio.sleep(delay=.005)\n", "f", ["2 range(100) polls sleeping 0.005"]),
    ("def f():\n    for _ in range(100):\n        trio.sleep(seconds=.005)\n        asyncio.sleep(HANG, result=.005)\n"
     "        asyncio.sleep(HANG, .005)\n", "f", []),
    ("def f():\n    for _ in range(10, 40, 3):\n        time.sleep(1)\n", "f", ["2 range(10) polls sleeping 1"]),
    ("def f():\n    for _ in range(100000):\n        time.sleep(1)\n    for _ in range(count):\n        time.sleep(.1)\n", "f", []),
    # Each sleep of a loop on its own, in either order, twice when written twice; in a loop's else clause, in a function
    # defined in the loop and in the loop's target; each loop of a nest on its own; an `async for`; not a sleep after the
    # loop.
    ("def f():\n    for _ in range(100):\n        time.sleep(5)\n        time.sleep(.005)\n    for _ in range(100):\n        time.sleep(.005)\n"
     "        time.sleep(5)\n", "f", ["2 range(100) polls sleeping 0.005", "5 range(100) polls sleeping 0.005"]),
    ("def f():\n    for _ in range(100):\n        time.sleep(.005)\n        time.sleep(.005)\n", "f",
     ["2 range(100) polls sleeping 0.005", "2 range(100) polls sleeping 0.005"]),
    ("def f():\n    for _ in range(100):\n        def g():\n            time.sleep(.005)\n    else:\n        time.sleep(.01)\n    time.sleep(.001)\n",
     "f", ["2 range(100) polls sleeping 0.01", "2 range(100) polls sleeping 0.005"]),
    ("def f():\n    for x[time.sleep(.02)] in range(100):\n        pass\n", "f", ["2 range(100) polls sleeping 0.02"]),
    ("def f():\n    for _ in range(10):\n        for _ in range(30000):\n            time.sleep(.005)\n    for _ in range(2):\n"
     "        for _ in range(3):\n            time.sleep(.005)\n", "f",
     ["2 range(10) polls sleeping 0.005", "5 range(2) polls sleeping 0.005", "6 range(3) polls sleeping 0.005"]),
    ("async def f():\n    async for _ in range(100):\n        await asyncio.sleep(.005)\n", "f", ["2 range(100) polls sleeping 0.005"]),
    # A call named range, with signed ints; a loop that never runs, whatever its interval; an interval of minus infinity.
    ("def f():\n    for _ in builtins.range(-5, +5):\n        time.sleep(.005)\n    for _ in range(0):\n        time.sleep(1e400)\n"
     "    for _ in range(0):\n        time.sleep(-1e400)\n    for _ in range(3):\n        time.sleep(-1e400)\n", "f",
     ["2 range(10) polls sleeping 0.005", "4 range(0) polls sleeping inf", "6 range(0) polls sleeping -inf", "8 range(3) polls sleeping -inf"]),
    # A sleep in a `while` loop, a comprehension or a generator expression is outside the forms; inside such a `for`
    # statement it is read.
    ("def f():\n    while waiting():\n        time.sleep(.005)\n    [time.sleep(.005) for _ in range(100)]\n"
     "    any(ready() or time.sleep(.005) for _ in range(100))\n", "f", []),
    ("def f():\n    for _ in range(3):\n        while waiting():\n            time.sleep(.005)\n        [time.sleep(.01) for _ in y]\n",
     "f", ["2 range(3) polls sleeping 0.005", "2 range(3) polls sleeping 0.01"]),
    # Nor a sleep in a `for` statement over anything but a call named range.
    ("def f():\n    for _ in trange(100):\n        time.sleep(.005)\n    for _ in [*range(100)]:\n        time.sleep(.005)\n", "f", []),
    # A step of 0 makes range() raise, so the loop never runs; a bool is not a number; the clock calls of the deadline form
    # are the three written as `time.<name>()`.
    ("def f():\n    for _ in range(1, 10, 0):\n        time.sleep(200)\n    for _ in range(True):\n        time.sleep(.005)\n"
     "    deadline = monotonic() + 5\n    later = time.monotonic_ns() + 5\n    cpu = time.process_time() + 5\n"
     "    argued = time.monotonic(1) + 5\n    assert time.time(x) - began < .5\n", "f",
     ["2 range(0) polls sleeping 200"]),
    # A negative interval makes a negative budget.
    ("def f():\n    for _ in range(3):\n        time.sleep(-1)\n", "f", ["2 range(3) polls sleeping -1"]),
    # The budget is the exact product of the count and the float written: 100 times 1.2 is just below the guard, and
    # 1200 times 0.1 just above it.
    ("def f():\n    for _ in range(100):\n        time.sleep(1.2)\n    for _ in range(1200):\n        time.sleep(.1)\n", "f",
     ["2 range(100) polls sleeping 1.2"]),
    # A parameter's default and a subscript target are not read; a wait after two `not`s is not left alone, and one after a
    # bracketed `not` is.
    ("def f(timeout=.5):\n    def g(read_timeout=1):\n        pass\n    x['timeout'] = .5\n    assert not not x.wait(.1)\n"
     "    assert (not x.wait(.2))\n", "f", ["5 wait(0.1)"]),
    ("def f():\n    assert not finished.wait(.1)\n    assert not finished.wait(timeout=.1), 'too early'\n", "f", []),
    # The message of such an `assert` is not inside the call, so it is read.
    ("def f():\n    assert not finished.wait(.1), thread.join(.2)\n", "f", ["2 join(0.2)"]),
    # A wait named bare, or whose limit is a dict entry or a deadline, is left alone with everything inside it when the
    # whole test of an `assert` is `not` followed by it; not when an `await` comes between, or when the call is only part
    # of the test.
    ("def f():\n    assert not wait(.1)\n    assert not x.wait(**{'timeout': .1})\n    assert not x.wait(time.monotonic() + .1)\n", "f", []),
    ("async def f():\n    assert not await x.wait(.1)\n    assert not x.wait(.1) or done\n    assert x.wait(.1) is False\n", "f",
     ["2 wait(0.1)", "3 wait(0.1)", "4 wait(0.1)"]),
    # A wait that fails the test when it runs out must be a hang guard, negated or not.
    ("def f():\n    if not release.wait(timeout=2):\n        raise AssertionError('not released')\n", "f", ["2 wait(timeout=2)"]),
    # Nested functions, lambdas and classes are read; a method is named through its class.
    ("def f():\n    def held():\n        gate.wait(60)\n    class Local:\n        def m(self):\n            thread.join(1)\n", "f",
     ["3 wait(60)", "6 join(1)"]),
    ("def f():\n    g = lambda: x.wait(1)\n", "f", ["2 wait(1)"]),
    ("class C:\n    def m(self):\n        self.gate.wait(60)\n    def other(self):\n        self.gate.wait(1)\n", "C.m", ["3 wait(60)"]),
    # A call that is not written as `f(...)` or `<x>.f(...)` is not a call named f.
    ("def f():\n    getattr(x, 'wait')(1)\n    x['join'](1)\n    calls[0](1)\n", "f", []),
    # Python reads a name in its NFKC form, so a name written in fullwidth letters is the same name; a string keeps its
    # letters.
    ("def f():\n    \uff57\uff41\uff49\uff54(.5)\n    x.join(\uff54\uff49\uff4d\uff45\uff4f\uff55\uff54=.5)\n"
     "    options = {'\uff54\uff49\uff4d\uff45\uff4f\uff55\uff54': .5}\n", "f", ["2 wait(0.5)", "3 join(timeout=0.5)"]),
    # Hostile values: a bool, alone and under a sign, a name, a call, a complex and a signed number.
    ("def f():\n    fetch(timeout=True)\n    wait(limit)\n    wait(float('inf'))\n    wait(1j)\n    wait(-1)\n    join(+1)\n"
     "    wait(-True)\n", "f", ["6 wait(-1)", "7 join(1)"]),
    # Signs in any number, an expression built from numbers, and a negated call that is not a wait.
    ("def f():\n    wait(- -1)\n    join(+-2)\n    result(--+3)\n    wait(1 + 1)\n    assert not future.exception(1)\n", "f",
     ["2 wait(1)", "3 join(-2)", "4 result(3)", "6 exception(1)"]),
    # Deep nesting: a thousand signs are read without recursion; a chain too deep for the parser raises its error.
    ("def f():\n    wait(" + "-" * 1000 + "1)\n", "f", ["2 wait(1)"]),
    ("def f():\n    wait(" + "-" * 100_000 + "1)\n", "f", MemoryError),
    # Zero, the float just below the guard, the guard, and infinite literals.
    ("def f():\n    wait(0)\n    wait(119.99999999999999)\n    wait(120)\n    wait(1e400)\n    wait(-1e400)\n", "f",
     ["2 wait(0)", "3 wait(119.99999999999999)", "6 wait(-inf)"]),
    # Signed zero; a dict with a key written twice, and a keyword written twice, which ast.parse accepts, each read; a
    # range() with no argument; a call with no argument.
    ("def f():\n    wait(-0.0)\n    options = {'timeout': 200, 'timeout': .5}\n    for _ in range():\n        time.sleep(.005)\n"
     "    x.wait()\n", "f", ["2 wait(-0.0)", "3 {'timeout': 0.5}"]),
    ("def f():\n    x.wait(timeout=200, timeout=.5)\n", "f", ["2 wait(timeout=0.5)"]),
    # A huge int written out, and one written as an expression.
    (f"def f():\n    wait({10 ** 400})\n    wait(10 ** 400)\n    result(-{10 ** 400})\n", "f", [f"4 result(-{10 ** 400})"]),
    # A huge poll, an infinite and a zero interval, and loops that never run.
    (f"def f():\n    for _ in range({10 ** 400}):\n        time.sleep(.005)\n    for _ in range(3):\n        time.sleep(1e400)\n"
     "    for _ in range(3):\n        time.sleep(0)\n    for _ in range(0):\n        time.sleep(200)\n    for _ in range(5, 0):\n"
     "        time.sleep(200)\n", "f", ["6 range(3) polls sleeping 0", "8 range(0) polls sleeping 200", "10 range(0) polls sleeping 200"]),
    # The third clock, time.time(), in both forms.
    ("def f():\n    deadline = time.time() + 5\n    assert time.time() - began < .5\n", "f", ["2 clock + 5", "3 elapsed compared with 0.5"]),
    # The edge of a polling budget: 120 times 1 is exactly the guard, and the float .005 is just above 0.005, so 24000
    # times .005 is just above the guard and 23999 times .005 below it.
    ("def f():\n    for _ in range(24000):\n        time.sleep(.005)\n    for _ in range(23999):\n        time.sleep(.005)\n"
     "    for _ in range(120):\n        time.sleep(1)\n", "f", ["4 range(23999) polls sleeping 0.005"]),
    # A number at a position that LIMITS does not give: a line for each call LIMITS names, and for get().
    ("def f():\n    x.join(HANG, 1)\n    x.result(HANG, 1)\n    x.exception(HANG, 1)\n    x.settimeout(HANG, 1)\n"
     "    threading.Timer(HANG, 1)\n    x.wait(HANG, HANG, 1)\n    asyncio.wait_for(1, HANG)\n    x.acquire(1, HANG)\n"
     "    socket.create_connection(1, HANG)\n    threading.Barrier(1, 1, HANG)\n    cache.get('key', 1)\n    queue.get(True, 1)\n", "f", []),
    # A position counts the arguments as written: through its class, a method's self is written first.
    ("def f():\n    threading.Thread.join(thread, .5)\n    threading.Event.wait(event, .5)\n", "f", ["3 wait(0.5)"]),
    # A name that GUARDED lists but the source does not define, and source that ast.parse refuses.
    ("def f():\n    pass\n", "g", AssertionError),
    ("class C:\n    def m(self):\n        pass\n", "C.n", AssertionError),
    ("def f():\n    wait('A\x00')\n", "f", SyntaxError),
    ("def f():\n    wait('A\ud800')\n", "f", UnicodeEncodeError),
]


@pins("two-checks", "named", "number-word", "reads", "numbers", "keyword", "attribute", "limits-form", "deadline", "elapsed", "polling", "negated",
      "unread", "untabled", "undefined", "parse-errors", "limits", "interval", "number", "iterations", "polled")
def test_the_first_check_finds_in_each_case_what_the_case_expects():
    wrong = []
    for source, name, expected in CASES:
        try:
            found = short_limits(source, name)
        except Exception as error:  # noqa: BLE001 - a row may expect the error
            found = type(error) if type(error) is expected else f"{type(error).__name__}: {error}"
        if found != expected:
            wrong.append(f"{source!r} ({name}): found {found}, expected {expected}")
    assert not wrong, "\n".join(wrong)


@pins("named", "limits-form", "polling", "limits", "interval", "arguments")
def test_each_argument_that_limits_and_interval_give_is_read_in_each_spelling_they_give_and_not_beside_it():
    # Each argument at its position and, when it has one, under its keyword, through each way of naming the call, with a
    # limit just below the guard and one at it; then, none of them read: the position after the last one, another
    # keyword, a call through getattr(), and a call of another name with the same positions and with each keyword that
    # the keyword form does not read.
    wrong = []

    def expect(statement, expected):
        found = short_limits(f"def f():\n    {statement}\n", "f")
        if found != expected:
            wrong.append(f"{statement!r}: found {found}, expected {expected}")

    for table, loop, below, at in ((LIMITS, "", math.nextafter(HANG_GUARD_SECONDS, 0), HANG_GUARD_SECONDS),
                                   (INTERVAL, "for _ in range(120):\n        ", math.nextafter(1, 0), 1)):
        for name, arguments in table.items():
            for position, keyword in arguments:
                for value in (below, at):
                    spellings = [(", ".join(["HANG"] * position + [repr(value)]), repr(value))]
                    spellings += [(f"{keyword}={value!r}", f"{keyword}={value!r}")] if keyword else []
                    for written, shown in spellings:
                        report = f"2 {name}({shown})" if table is LIMITS else f"2 range(120) polls sleeping {value}"
                        for called in (name, f"x.{name}", f"x().y.{name}"):
                            expect(f"{loop}{called}({written})", [report] if value == below else [])
            following = 1 + max(position for position, _ in arguments)
            others = [f"x.{name}({', '.join(['HANG'] * following + [repr(below)])})", f"x.{name}(limit={below!r})",
                      f"getattr(x, {name!r})({below!r})"]
            others += [f"x.{name}_({', '.join(['HANG'] * position + [repr(below)])})" for position, _ in arguments]
            others += [f"x.{name}_({keyword}={below!r})" for _, keyword in arguments if keyword and not _limit_name(keyword)]
            for other in others:
                expect(f"{loop}{other}", [])
    assert not wrong, "\n".join(wrong)


def _spelling(module: str, name: str, parameter: str) -> tuple[int | None, str | None]:
    # The position, from 0 and not counting self, and the keyword, if any, of a parameter of a call of the standard
    # library, read from its source, since the test session's network boundary (conftest.py) replaces
    # socket.create_connection. The two builtins that SIGNATURES lists, time.sleep and socket.settimeout, have no Python
    # source; each takes its one parameter at position 0, and a call with it as a keyword raises TypeError.
    found = importlib.import_module(module)
    try:
        found = ast.parse(Path(inspect.getsourcefile(found)).read_text(encoding="utf-8"))
        for part in name.split("."):
            found = next(node for node in ast.iter_child_nodes(found) if isinstance(node, DEFINITIONS) and node.name == part)
    except (TypeError, StopIteration):
        target = socket.socket() if module == "socket" else importlib.import_module(module)
        call = getattr(target, name.rpartition(".")[2])
        try:
            with pytest.raises(TypeError, match="takes no keyword arguments"):
                call(**{parameter: 0})
            with pytest.raises(TypeError, match="takes exactly one argument"):
                call(0, 0)
            call(0)
        finally:
            if module == "socket":
                target.close()
        return 0, None
    arguments = found.args
    positional = [item.arg for item in arguments.posonlyargs + arguments.args if item.arg != "self"]
    keywords = [item.arg for item in arguments.args + arguments.kwonlyargs]
    return (positional.index(parameter) if parameter in positional else None, parameter if parameter in keywords else None)


@pins("limits", "interval")
def test_limits_and_interval_give_the_positions_and_keywords_of_the_standard_library_calls_that_signatures_lists():
    tables = {**LIMITS, **INTERVAL}
    assert set(SIGNATURES) == set(tables)
    for name, calls in SIGNATURES.items():
        spellings = {_spelling(module, there, parameter) for module, there, parameter in calls}
        assert set(tables[name]) == spellings and len(tables[name]) == len(spellings), name


@pins("two-checks", "deadlines-check", "untabled", "undefined", "parse-errors", "clock-call", "listed-once")
def test_each_listed_deadline_test_calls_controlled_clock_and_none_of_the_three_clock_calls():
    off = [f"{path}::{name}" for path, name in listed_once(DEADLINES, "DEADLINES")
           if not on_the_controlled_clock((TESTS / path).read_text(encoding="utf-8"), name)]
    assert not off, "Run these deadline tests on a ControlledClock (backend/tests/controlled_clock.py):\n" + "\n".join(off)
    # A call, another class, a bare name, a method; then each of the three clocks read beside the controlled one; the
    # controlled clock read through its own names; and a clock call that is not written as `time.<name>()`.
    cases = [("def f():\n    clock = ControlledClock(monkeypatch, transport)\n", "f", True), ("def f():\n    clock = Clock()\n", "f", False),
             ("def f():\n    ControlledClock\n", "f", False), ("class C:\n    def m(self):\n        controlled_clock.ControlledClock(mp, m)\n", "C.m", True),
             ("def f():\n    clock = ControlledClock(mp, m)\n    began = time.monotonic()\n", "f", False),
             ("def f():\n    clock = ControlledClock(mp, m)\n    def later():\n        return time.time()\n", "f", False),
             ("def f():\n    clock = ControlledClock(mp, m)\n    assert time.perf_counter() - began < HANG\n", "f", False),
             ("def f():\n    clock = ControlledClock(mp, m)\n    clock.monotonic()\n    transport.time.monotonic()\n", "f", True),
             ("def f():\n    clock = ControlledClock(mp, m)\n    time.monotonic(1)\n", "f", True)]
    assert [on_the_controlled_clock(source, name) for source, name, _ in cases] == [expected for _, _, expected in cases]
    with pytest.raises(AssertionError):
        on_the_controlled_clock("def f():\n    pass\n", "g")
    with pytest.raises(SyntaxError):
        on_the_controlled_clock("def f():\n    ControlledClock('A\x00')\n", "f")
    with pytest.raises(AssertionError, match="twice"):
        listed_once(("test_x.py::f", "test_x.py::g", "test_x.py::f"), "DEADLINES")
    assert listed_once(("test_x.py::f", "integration/test_y.py::C.m"), "GUARDED") == [("test_x.py", "f"), ("integration/test_y.py", "C.m")]
    assert listed_once(("test_x.py::f", "test_x.py::g"), "GUARDED") == [("test_x.py", "f"), ("test_x.py", "g")]


@pins("fetch-guard")
def test_the_fetch_guard_is_the_longest_deadline_public_addresses_and_collect_source_accept(monkeypatch):
    """public_addresses and collect_source take a deadline of FETCH_GUARD_SECONDS and refuse the next float above it, and
    collect_source's refusal consumes no page of its allowance."""
    from round_robin.research import fetcher

    class Reached(Exception):
        pass

    class Transport:
        def get(self, target, *, timeout, byte_limit):
            raise Reached

    def resolver(hostname):
        return ["93.184.216.34"]

    longer = math.nextafter(FETCH_GUARD_SECONDS, math.inf)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 443))])
    assert fetcher.public_addresses("evidence.invalid", timeout=FETCH_GUARD_SECONDS) == ["93.184.216.34"]
    with pytest.raises(fetcher.FetchUnavailable, match="deadline unavailable"):
        fetcher.public_addresses("evidence.invalid", timeout=longer)
    allowance = fetcher.FetchAllowance(registered_urls={"candidate": "https://evidence.invalid/facts"})
    with pytest.raises(fetcher.FetchRejected, match="allowance is exhausted"):
        fetcher.collect_source("candidate", allowance, transport=Transport(), resolver=resolver, timeout=longer)
    assert allowance.pages == 0
    with pytest.raises(Reached):
        fetcher.collect_source("candidate", allowance, transport=Transport(), resolver=resolver, timeout=FETCH_GUARD_SECONDS)
    assert allowance.pages == 1


def test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title():
    assert problems(BEHAVIOURS, TITLES, {KEY: sys.modules[__name__]}, [__file__]) == []
