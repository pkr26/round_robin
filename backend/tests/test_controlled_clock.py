"""backend/tests/controlled_clock.py: each behaviour its texts state, pinned by a test (BEHAVIOURS, checked by the rules of
backend/tests/council/documented.py), and test_the_clock_sees_each_listed_miss_inside_its_view_and_none_outside_it, which
runs a small caller through each way to miss a deadline that MISSES lists."""
import math
import threading
import time
import types

import pytest

from backend.tests import controlled_clock
from backend.tests.controlled_clock import START, ControlledClock
from backend.tests.council.documented import Behaviour as B, pins, problems
from backend.tests.council.simulator_support import hostile_values
from backend.tests.hang_guard import HANG_GUARD_SECONDS

KEY = "controlled_clock"
CLASS, SEMAPHORE = f"{KEY}.ControlledClock", f"{KEY}.ControlledClock.semaphore"
TITLES = [(KEY, "A clock that one test controls, with checked waits, for a test whose subject is a product function's deadline.")]
#: Each behaviour that the docstrings and ``#:`` comments of backend/tests/controlled_clock.py state, by name.
BEHAVIOURS = {
    "names": B(KEY, "ControlledClock(monkeypatch, module) gives the module two names of its own for the test, and raises AttributeError for "
                    "a module that lacks either of them.", CLASS),
    "time-name": B(KEY, "Its `time` has monotonic(), which reads clock.now, and sleep(), a checked wait, and nothing else.", f"{CLASS}.monotonic"),
    "threading-name": B(KEY, "Its `threading` has Event and Thread, subclasses of threading's own whose wait() and join() are checked waits, "
                             "and nothing else.", CLASS),
    "stand-in": B(KEY, "semaphore(slots, slot_wait=...) makes a stand-in for a capacity semaphore; the test installs it in place of the "
                       "module's own.", f"{CLASS}.semaphore"),
    "recorded": B(KEY, 'Inside `with clock.call(deadline):`, each checked wait, and each acquire of a stand-in, is recorded in clock.waits as '
                       '(what, limit, left), where what is "sleep", "Event.wait", "Thread.join" or "acquire", and left is the deadline less '
                       'clock.now when it begins.', f"{CLASS}._begin"),
    "checked": B(KEY, "It fails at once unless its limit is an int or a float, but not a bool, from 0 to left.", f"{CLASS}._begin"),
    "on-wait": B(KEY, "It then calls on_wait(what), when the test has set on_wait.", f"{CLASS}._begin"),
    "real-wait": B(KEY, "A checked wait then waits as asked, in real time:", f"{CLASS}.sleep"),
    "moves": B(KEY, "one that runs out moves clock.now on by its limit, and one that ends early leaves it.", CLASS),
    "slot-moves": B(KEY, "An acquire that takes a slot moves clock.now on by slot_wait, without a wait in real time.", f"{CLASS}.semaphore"),
    "outside": B(KEY, "Outside the block each checked wait does what threading's own wait() or join(), or time.sleep(), does, and an acquire "
                      "leaves clock.now; neither is checked or recorded.", f"{CLASS}.call"),
    "arguments": B(KEY, "call() takes a deadline that is a finite float, and semaphore() a number of slots that is an int, but not a bool, of 0 "
                        "or more and a slot_wait that is an int or a float, but not a bool, from 0 to the largest float; another value fails.",
                   f"{KEY}._within"),
    "view": B(KEY, "The clock sees only the module's names `time` and `threading`, and the stand-in. A wait the module makes in another way, "
                   "such as through a name bound by `from time import sleep` or through `__import__(\"time\")`, is outside its view.", CLASS),
    "start": B(f"{KEY}.START", "Where clock.now starts, in seconds.", f"{KEY}.START"),
    "threads": B(CLASS, "clock.threads holds each Thread the module makes, in order.", CLASS),
    "non-blocking": B(SEMAPHORE, "Its acquire() fails when it does not block, because a non-blocking acquire is not modelled;", SEMAPHORE),
    "full": B(SEMAPHORE, "when every slot is taken, because a wait for a free slot is not modelled;", SEMAPHORE),
    "slot-wait": B(SEMAPHORE, "and, inside a call, when its limit is shorter than slot_wait.", SEMAPHORE),
    "release": B(SEMAPHORE, "Its release() frees a slot, and raises ValueError when no slot is taken.", SEMAPHORE),
    "assert-waits": B(f"{CLASS}.assert_each_wait_was_what_was_left",
                      "Assert that the waits recorded are ``whats``, in that order, each with a limit that is an int or a float, but not a "
                      "bool, equal to what was left.", f"{CLASS}.assert_each_wait_was_what_was_left"),
    "exact": B(f"{CLASS}.assert_each_wait_was_what_was_left", "Equal is exact, so a limit one float step away from what was left fails.",
               f"{CLASS}.assert_each_wait_was_what_was_left"),
}


def toy(source: str) -> types.ModuleType:
    module = types.ModuleType("toy_lookup")
    exec(compile(source, "toy_lookup", "exec"), module.__dict__)
    return module


#: A caller shaped like providers/transport.py _addresses and research/fetcher.py public_addresses: a wait for a capacity
#: slot, a worker thread, and a wait for the worker within the caller's deadline.
CALLER = '''import threading, time
CAPACITY = threading.BoundedSemaphore(2)
def lookup(timeout, answer):
    deadline = time.monotonic() + timeout
    if not CAPACITY.acquire(timeout=deadline - time.monotonic()):
        raise TimeoutError("capacity")
    finished = threading.Event()
    def work():
        try:
            answer.wait()
        finally:
            CAPACITY.release()
            finished.set()
    threading.Thread(target=work, daemon=True).start()
    if not finished.wait(deadline - time.monotonic()):
        raise TimeoutError("deadline")
    return "answer"
'''
IMPORTS = "import threading, time\n"
WAIT = "    if not finished.wait(deadline - time.monotonic()):\n"
START_WORKER = "    threading.Thread(target=work, daemon=True).start()\n"
#: Ways a caller can miss its deadline, as changes to CALLER, and whether the clock sees each.
MISSES = {
    "a wait with no limit": ([(WAIT, "    if not finished.wait():\n")], True),
    "a wait longer than what is left": ([(WAIT, "    if not finished.wait(deadline - time.monotonic() + 1):\n")], True),
    "the whole timeout again, not what is left": ([(WAIT, "    if not finished.wait(timeout):\n")], True),
    "a sleep before the wait": ([(WAIT, "    time.sleep(.125)\n" + WAIT)], True),
    "a join of the worker before the wait": ([(START_WORKER, "    worker = threading.Thread(target=work, daemon=True)\n    worker.start()\n    worker.join(.125)\n")], True),
    "a capacity wait with no limit": ([("CAPACITY.acquire(timeout=deadline - time.monotonic())", "CAPACITY.acquire()")], True),
    "a wait cut short": ([(WAIT, "    if not finished.wait((deadline - time.monotonic()) / 2):\n")], True),
    "a bool for a limit": ([(WAIT, "    if not finished.wait(True):\n")], True),
    "the real clock in place of the module's": ([(IMPORTS, IMPORTS + "from time import monotonic as real\n"),
                                                 (WAIT, "    if not finished.wait(deadline - real()):\n")], True),
    "a check the caller swallows": ([(WAIT, "    try:\n        finished.wait(10)\n    except Exception:\n        pass\n" + WAIT)], True),
    "a sleep through a name bound by from time import sleep": ([(IMPORTS, IMPORTS + "from time import sleep\n"), (WAIT, "    sleep(.01)\n" + WAIT)], False),
    "a sleep through __import__(\"time\")": ([(WAIT, "    __import__('time').sleep(.01)\n" + WAIT)], False),
}
#: The caller's timeout when its worker stalls, so that the wait for it runs out quickly, and when the worker answers, so
#: that the real wait for the answer only stops a hang.
TIMEOUTS = {True: .1, False: HANG_GUARD_SECONDS}
SLOT_WAIT = .025


class Answer(threading.Event):
    """The worker's answer: its wait without a limit ends at the hang guard, so a caller that waits for the worker without
    a limit, past a clock that does not check it, fails instead of hanging."""

    def wait(self, timeout=None):
        return super().wait(HANG_GUARD_SECONDS if timeout is None else timeout)


def run_caller(source: str, *, stalls: bool):
    """Run ``source``'s lookup with its timeout from TIMEOUTS on the clock, with a stand-in that takes SLOT_WAIT for a slot.
    The worker answers once the caller waits for it, or, when ``stalls``, only after the call. Returns the clock and what
    lookup returned, or the AssertionError or TimeoutError it raised."""
    module, answer = toy(source), Answer()
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        module.CAPACITY = clock.semaphore(2, slot_wait=SLOT_WAIT)
        if not stalls:
            clock.on_wait = lambda what: answer.set() if what == "Event.wait" else None
        try:
            with clock.call(clock.now + TIMEOUTS[stalls]):
                try:
                    outcome = module.lookup(TIMEOUTS[stalls], answer)
                except (AssertionError, TimeoutError) as error:
                    outcome = error
        finally:
            answer.set()
            for thread in clock.threads:
                threading.Thread.join(thread, HANG_GUARD_SECONDS)
    return clock, outcome


def seen(clock: ControlledClock, outcome, stalls: bool) -> bool:
    """Whether the clock shows a miss: a wait failed its check, the waits were not one for a slot and one for the worker,
    each for what was left, the caller ended past its deadline, or it did not end as a correct caller does."""
    try:
        clock.assert_each_wait_was_what_was_left("acquire", "Event.wait")
    except AssertionError:
        return True
    ended = isinstance(outcome, TimeoutError) if stalls else outcome == "answer"
    return isinstance(outcome, AssertionError) or clock.now > clock.deadline or not ended


@pins("checked", "moves", "slot-moves", "assert-waits", "view")
def test_the_clock_sees_each_listed_miss_inside_its_view_and_none_outside_it():
    """The correct caller passes, whether its worker answers or stalls, and ends at its deadline when it stalls; the clock
    sees each entry of MISSES that it marks as seen, whether the worker answers or stalls, and not the other."""
    wrong = []
    for stalls in (False, True):
        clock, outcome = run_caller(CALLER, stalls=stalls)
        if seen(clock, outcome, stalls) or (clock.now == clock.deadline) != stalls:
            wrong.append(f"the correct caller (stalls={stalls}): {outcome!r}, {clock.waits}, now - deadline = {clock.now - clock.deadline}")
    for name, (changes, visible) in MISSES.items():
        source = CALLER
        for old, new in changes:
            assert source.count(old) == 1, name
            source = source.replace(old, new)
        for stalls in (False, True):
            clock, outcome = run_caller(source, stalls=stalls)
            if seen(clock, outcome, stalls) != visible:
                wrong.append(f"{name} (stalls={stalls}): seen is {not visible}: {outcome!r}, {clock.waits}")
    assert not wrong, "\n".join(wrong)


#: Each extra value of the sweep of a checked wait's limit, by label, as a function of what is left.
EDGES = {"left": lambda left: left, "just past left": lambda left: math.nextafter(left, math.inf), "just below 0": lambda left: -5e-324,
         "0.0": lambda left: 0.0}
#: The labels of the values a checked wait takes, by what is left: 2 s for a wait that ends at once, and nothing for a
#: sleep, so that no value of the sweep sleeps.
TAKEN = {2.0: {"0", "1", "1.5", "-0.0", "the smallest float", "left", "0.0"}, 0.0: {"0", "-0.0", "left", "0.0"}}


@pins("checked")
def test_a_checked_wait_takes_only_an_int_or_a_float_from_zero_to_what_is_left(monkeypatch):
    """Each value of the shared hostile table (backend/tests/council/simulator_support.py hostile_values), and the edges of
    EDGES, as the limit of each kind of checked wait and of a stand-in's acquire. The event is set, the thread has ended and
    the stand-in has a slot for every value, so a wait that its check lets through ends at once."""
    module = toy("import threading, time\n")
    clock = ControlledClock(monkeypatch, module)
    event, thread, capacity = module.threading.Event(), module.threading.Thread(target=lambda: None), clock.semaphore(10 ** 6)
    event.set()
    thread.start()
    threading.Thread.join(thread, HANG_GUARD_SECONDS)
    waits = {"Event.wait": (event.wait, 2.0), "Thread.join": (thread.join, 2.0), "acquire": (lambda limit: capacity.acquire(timeout=limit), 2.0),
             "sleep": (module.time.sleep, 0.0)}
    wrong = []
    for what, (wait, left) in waits.items():
        values = {**hostile_values(), **{label: edge(left) for label, edge in EDGES.items()}}
        for label, value in values.items():
            with clock.call(clock.now + left):
                try:
                    wait(value)
                    took = True
                except AssertionError:
                    took = False
                except Exception as error:  # noqa: BLE001 - any other error is a wrong answer too
                    took = type(error).__name__
            if took is not (label in TAKEN[left]) or clock.waits[-1][::2] != (what, left):
                wrong.append(f"{what} {label}: {took!r}")
    assert not wrong, wrong


@pins("names", "time-name", "threading-name", "start", "threads")
def test_the_module_gets_two_names_of_its_own_for_the_test_and_its_own_names_back_after():
    module = toy(CALLER)
    real_time, real_threading = module.time, module.threading
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        assert module.time.monotonic() == clock.now == START
        clock.now += 1.5
        assert module.time.monotonic() == START + 1.5 and module.time.sleep == clock.sleep
        assert sorted(vars(module.time)) == ["monotonic", "sleep"] and sorted(vars(module.threading)) == ["Event", "Thread"]
        assert issubclass(module.threading.Event, threading.Event) and issubclass(module.threading.Thread, threading.Thread)
        assert module.threading.Event is not threading.Event and module.threading.Thread is not threading.Thread
        made = [module.threading.Thread(target=lambda: None) for _ in range(3)]
        threading.Thread(target=lambda: None)  # threading's own: not one the module makes
        assert clock.threads == made
    assert module.time is real_time and module.threading is real_threading
    for lacking in ("time", "threading"):
        bare = toy("import threading, time\n")
        delattr(bare, lacking)
        with pytest.MonkeyPatch.context() as patch, pytest.raises(AttributeError):
            ControlledClock(patch, bare)


@pins("recorded", "on-wait", "stand-in")
def test_inside_a_call_each_checked_wait_is_recorded_with_what_was_left_and_on_wait_follows_its_check():
    module, calls = toy("import threading, time\n_DNS_CAPACITY = threading.BoundedSemaphore(2)\n"), []
    own = module._DNS_CAPACITY
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        clock.on_wait = lambda what: calls.append((what, len(clock.waits)))
        event, thread, capacity = module.threading.Event(), module.threading.Thread(target=lambda: None), clock.semaphore(1, slot_wait=.25)
        assert module._DNS_CAPACITY is own  # the test installs the stand-in itself
        event.set()
        thread.start()
        threading.Thread.join(thread, HANG_GUARD_SECONDS)
        with clock.call(clock.now + 4):
            assert capacity.acquire(timeout=4)
            assert event.wait(3.5)
            thread.join(2)
            module.time.sleep(0)
            with pytest.raises(AssertionError):
                event.wait(4)
        assert clock.waits == [("acquire", 4, 4.0), ("Event.wait", 3.5, 3.75), ("Thread.join", 2, 3.75), ("sleep", 0, 3.75), ("Event.wait", 4, 3.75)]
        assert calls == [("acquire", 1), ("Event.wait", 2), ("Thread.join", 3), ("sleep", 4)]


def set_once_waited_on(event):
    """Set ``event`` once a thread is blocked in its wait (threading.Event's condition then holds a waiter)."""
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not event._cond._waiters:
        assert time.monotonic() < deadline, "nothing waited for the event"
        time.sleep(.001)
    event.set()


@pins("real-wait", "moves", "slot-moves")
def test_a_checked_wait_waits_in_real_time_and_moves_the_clock_only_when_it_runs_out():
    module = toy("import threading, time\n")
    # What the clock asks of threading's own wait() and join(), for the event and the thread in `mine`, and of time.sleep.
    asked, mine = [], []
    own_wait, own_join = threading.Event.wait, threading.Thread.join

    def asked_wait(self, timeout=None):
        if any(self is item for item in mine):
            asked.append(("Event.wait", timeout))
        return own_wait(self, timeout)

    def asked_join(self, timeout=None):
        if any(self is item for item in mine):
            asked.append(("Thread.join", timeout))
        return own_join(self, timeout)

    def asked_sleep(seconds):
        asked.append(("sleep", seconds))
        time.sleep(seconds)

    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        patch.setattr(threading.Event, "wait", asked_wait)
        patch.setattr(threading.Thread, "join", asked_join)
        patch.setattr(controlled_clock, "time", types.SimpleNamespace(sleep=asked_sleep))
        answered, stalled, ended = module.threading.Event(), module.threading.Event(), module.threading.Thread(target=lambda: None)
        ended.start()
        own_join(ended, HANG_GUARD_SECONDS)
        setter = threading.Thread(target=set_once_waited_on, args=(answered,), daemon=True)
        setter.start()
        step = 1 / 8  # exact in binary, so each sum below is exact
        with clock.call(clock.now + HANG_GUARD_SECONDS + 1):
            began = clock.now
            # Another thread sets the event only once this wait has blocked in it: a stand-in that did not wait would
            # return False.
            assert answered.wait(HANG_GUARD_SECONDS) and clock.now == began
            ended.join(step)
            assert clock.now == began  # the join of a thread that has ended ends early
            held = threading.Event()  # threading's own: the thread's wait is not the caller's
            alive = module.threading.Thread(target=held.wait, daemon=True)
            alive.start()
            mine += [stalled, alive]
            # Each wait that runs out takes at least its limit in real time, less a millisecond for the clocks' rounding,
            # and asks threading's own wait() or join(), or time.sleep(), for exactly its limit.
            for wait in (lambda: stalled.wait(step), lambda: alive.join(step), lambda: module.time.sleep(step)):
                really = time.monotonic()
                assert not wait()
                assert time.monotonic() - really >= step - .001
            assert asked == [("Event.wait", step), ("Thread.join", step), ("sleep", step)]
            assert clock.now == began + 3 * step
            assert clock.semaphore(1, slot_wait=.5).acquire(timeout=1) and clock.now == began + 3 * step + .5
            assert clock.semaphore(1, slot_wait=.5).acquire(timeout=.5) and clock.now == began + 3 * step + 1
        held.set()
        threading.Thread.join(alive, HANG_GUARD_SECONDS)
        setter.join(HANG_GUARD_SECONDS)
        # An acquire's slot_wait is time on the clock only: one twice the hang guard takes less than the guard in real time.
        with clock.call(clock.now + 4 * HANG_GUARD_SECONDS):
            really, before = time.monotonic(), clock.now
            assert clock.semaphore(1, slot_wait=2 * HANG_GUARD_SECONDS).acquire(timeout=2 * HANG_GUARD_SECONDS)
            assert time.monotonic() - really < HANG_GUARD_SECONDS and clock.now == before + 2 * HANG_GUARD_SECONDS


@pins("outside")
def test_outside_a_call_a_checked_wait_is_neither_checked_nor_recorded():
    module = toy("import threading, time\n")
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        event, thread, capacity = module.threading.Event(), module.threading.Thread(target=lambda: None), clock.semaphore(1, slot_wait=.25)
        event.set()
        thread.start()
        with clock.call(clock.now + 1):
            pass
        assert event.wait(None) and event.wait(-1)
        assert not module.threading.Event().wait(.001)
        thread.join(None)
        module.time.sleep(0)
        with pytest.raises(ValueError):
            module.time.sleep(-1)  # as time.sleep does
        assert capacity.acquire()
        assert clock.waits == [] and clock.now == START


@pins("non-blocking", "full", "slot-wait", "release")
def test_a_stand_in_refuses_what_it_does_not_model():
    module = toy("import threading, time\n")
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        capacity = clock.semaphore(1, slot_wait=.5)
        with pytest.raises(AssertionError, match="non-blocking"):
            capacity.acquire(False)
        with clock.call(clock.now + 10):
            with pytest.raises(AssertionError, match="slot_wait"):
                capacity.acquire(timeout=.25)
            with pytest.raises(AssertionError, match="non-blocking"):
                capacity.acquire(False, 1)
            assert capacity.acquire(timeout=.5)  # a limit equal to slot_wait is not shorter
            with pytest.raises(AssertionError, match="every slot"):
                capacity.acquire(timeout=1)
        capacity.release()
        assert capacity.acquire(timeout=.25)  # outside a call, a limit shorter than slot_wait is not checked
        with pytest.raises(AssertionError, match="every slot"):
            capacity.acquire()
        capacity.release()
        with pytest.raises(ValueError):
            capacity.release()
        assert capacity.acquire()


@pins("assert-waits", "exact")
def test_the_waits_must_be_those_named_in_order_each_for_what_was_left():
    module = toy("import threading, time\n")
    with pytest.MonkeyPatch.context() as patch:
        clock = ControlledClock(patch, module)
        for waits in ([("acquire", 1.0, 1.0), ("Event.wait", .5, .5)], [("acquire", 1, 1.0), ("Event.wait", .5, .5)]):
            clock.waits[:] = waits
            clock.assert_each_wait_was_what_was_left("acquire", "Event.wait")
        for whats, waits in [(("Event.wait", "acquire"), None), (("acquire",), None), (("acquire", "Event.wait", "sleep"), None),
                             ((), None), (("acquire", "Event.wait"), [("acquire", 1.0, 1.0), ("Event.wait", .25, .5)]),
                             (("acquire", "Event.wait"), [("acquire", 1.0, 1.0), ("Event.wait", .75, .5)]),
                             (("acquire", "Event.wait"), [("acquire", True, 1.0), ("Event.wait", .5, .5)]),
                             (("acquire", "Event.wait"), [("acquire", 1.0, 1.0), ("Event.wait", math.nextafter(.5, math.inf), .5)]),
                             (("acquire", "Event.wait"), [("acquire", 1.0, 1.0), ("Event.wait", math.nextafter(.5, 0), .5)])]:
            clock.waits[:] = waits or [("acquire", 1.0, 1.0), ("Event.wait", .5, .5)]
            with pytest.raises(AssertionError):
                clock.assert_each_wait_was_what_was_left(*whats)


def test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title():
    assert problems(BEHAVIOURS, TITLES, {KEY: controlled_clock}, [__file__]) == []


@pins("arguments")
def test_a_deadline_and_a_stand_in_take_only_the_values_they_name(monkeypatch):
    """Each value of the shared hostile table, as call()'s deadline and as semaphore()'s slots and slot_wait."""
    clock = ControlledClock(monkeypatch, toy("import threading, time\n"))
    finite_floats = {"1.5", "-0.0", "the smallest float", "the largest float"}
    whole = {"0", "1", "an int past a float", "2**63", "2**64 - 1", "2**64"}
    durations = {"0", "1", "1.5", "-0.0", "the smallest float", "the largest float", "2**63", "2**64 - 1", "2**64"}

    def enter(deadline):
        with clock.call(deadline):
            pass

    wrong = []
    for label, value in hostile_values().items():
        for what, taken, attempt in (("deadline", finite_floats, lambda: enter(value)), ("slots", whole, lambda: clock.semaphore(value)),
                                     ("slot_wait", durations, lambda: clock.semaphore(1, slot_wait=value))):
            try:
                attempt()
                took = True
            except AssertionError:
                took = False
            except Exception as error:  # noqa: BLE001 - any other error is a wrong answer too
                took = type(error).__name__
            if took is not (label in taken):
                wrong.append(f"{what} {label}: {took!r}")
    assert not clock.active and not wrong, wrong
