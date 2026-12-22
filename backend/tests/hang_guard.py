"""How long a test in backend/tests lets a child Python process that imports the application run before treating it as hung.

A test's wall-clock limit on such a child is there to stop a hang, so it must never fire because the machine
is busy. Two things make a healthy child slow. The official gate runs the backend suite under coverage with
`patch = subprocess` (.coveragerc), so a child started from the suite's interpreter with the suite's environment
is measured too, and on Python 3.12 a measured child pays for the tracer on the code it imports: on 2026-12-16
importing pypdf took about 4.7 s of CPU in such a child, against about 0.04 s without coverage. Other runs also
share the CPU. A 15 s limit on the PDF font recovery test's child, which needs about 5.5 s of CPU under coverage,
timed out in the gate under load.

Use HANG_GUARD_SECONDS, or more, for every limit that covers the start and the imports of such a child: a
subprocess timeout, a communicate() or wait() timeout, an alarm inside the child, and a deadline that a test
polls while such a child starts. When a test cares how fast the child's own work is, time that work inside the
child, after its imports. A child that does not import the application, and a wait for a child to exit after it
or its parent has been signalled to stop, are outside this rule.

test_child_process_hang_guards.py enforces the rule for the forms its docstring lists, which include a launch
helper's timeout parameter, such as tier0()'s in tier0/test_tier0.py. It cannot read a deadline that a test
polls: the deadlines that cover such a child's start in integration/test_worker_processes.py,
integration/test_image_processes.py and tier0/test_tier0.py use HANG_GUARD_SECONDS without its help.

Use HANG_GUARD_SECONDS, or more, also for a limit on a wait inside the test's own process (for an event, a lock, a
barrier, a future, a thread, an asyncio task or a condition the test polls) when the limit is there only to stop a hang;
where the product refuses a longer deadline, use the product's own maximum, such as FETCH_GUARD_SECONDS for
public_addresses and collect_source in research/fetcher.py. When a test must show that one thing happens while another
is still blocked, assert that order instead of timing it. When the subject of a test is a deadline, check that deadline
on a clock the test controls, such as controlled_clock.py's, or by something a slow machine cannot change, such as an
order of readings, not by timing the call on the wall clock. docs/adr/0101 states these rules, with the measurements of
baselines B6 and B6b behind them. test_in_process_hang_guards.py checks the tests its tables list, as its docstring
states.
"""

HANG_GUARD_SECONDS = 120
#: The longest deadline public_addresses and collect_source in research/fetcher.py accept.
FETCH_GUARD_SECONDS = 30
