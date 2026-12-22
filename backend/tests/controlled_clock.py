"""A clock that one test controls, with checked waits, for a test whose subject is a product function's deadline.

ControlledClock(monkeypatch, module) gives the module two names of its own for the test, and raises AttributeError for
a module that lacks either of them. Its `time` has monotonic(), which reads clock.now, and sleep(), a checked wait, and
nothing else. Its `threading` has Event and Thread, subclasses of threading's own whose wait() and join() are checked
waits, and nothing else. semaphore(slots, slot_wait=...) makes a stand-in for a capacity semaphore; the test installs
it in place of the module's own.

Inside `with clock.call(deadline):`, each checked wait, and each acquire of a stand-in, is recorded in clock.waits as
(what, limit, left), where what is "sleep", "Event.wait", "Thread.join" or "acquire", and left is the deadline less
clock.now when it begins. It fails at once unless its limit is an int or a float, but not a bool, from 0 to left. It
then calls on_wait(what), when the test has set on_wait. A checked wait then waits as asked, in real time: one that
runs out moves clock.now on by its limit, and one that ends early leaves it. An acquire that takes a slot moves
clock.now on by slot_wait, without a wait in real time. Outside the block each checked wait does what threading's own
wait() or join(), or time.sleep(), does, and an acquire leaves clock.now; neither is checked or recorded.

call() takes a deadline that is a finite float, and semaphore() a number of slots that is an int, but not a bool, of 0
or more and a slot_wait that is an int or a float, but not a bool, from 0 to the largest float; another value fails.

The clock sees only the module's names `time` and `threading`, and the stand-in. A wait the module makes in another way,
such as through a name bound by `from time import sleep` or through `__import__("time")`, is outside its view.
"""
from contextlib import contextmanager
import sys
import threading
import time
from types import SimpleNamespace

#: Where clock.now starts, in seconds.
START = 1e9


def _within(value, low, high) -> bool:
    # A comparison of an int with a float is exact, so a huge int raises no OverflowError, and NaN is never within.
    return (type(value) is int or type(value) is float) and low <= value <= high


def _shown(value) -> str:
    # A value other than a float or an int of at most 64 bits is shown by its type's name, and an int by its number of
    # bits, never by its repr.
    if type(value) is float or type(value) is int and value.bit_length() <= 64:
        return repr(value)
    return f"an int of {value.bit_length()} bits" if type(value) is int else f"a {type(value).__name__}"


class ControlledClock:
    """clock.threads holds each Thread the module makes, in order."""

    def __init__(self, monkeypatch, module):
        self.now, self.deadline, self.active, self.on_wait = START, None, False, None
        self.waits: list[tuple[str, object, float]] = []
        self.threads: list[threading.Thread] = []
        clock = self

        class Event(threading.Event):
            def wait(self, timeout=None):
                if not clock.active:
                    return super().wait(timeout)
                clock._begin("Event.wait", timeout)
                if super().wait(timeout):
                    return True
                clock.now += timeout
                return False

        class Thread(threading.Thread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                clock.threads.append(self)

            def join(self, timeout=None):
                if not clock.active:
                    return super().join(timeout)
                clock._begin("Thread.join", timeout)
                super().join(timeout)
                if self.is_alive():
                    clock.now += timeout

        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=self.monotonic, sleep=self.sleep))
        monkeypatch.setattr(module, "threading", SimpleNamespace(Event=Event, Thread=Thread))

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds) -> None:
        if not self.active:
            time.sleep(seconds)
            return
        self._begin("sleep", seconds)
        time.sleep(seconds)
        self.now += seconds

    @contextmanager
    def call(self, deadline: float):
        if type(deadline) is not float or not _within(deadline, -sys.float_info.max, sys.float_info.max):
            raise AssertionError(f"a deadline of {_shown(deadline)}: not a finite float")
        self.deadline, self.active = deadline, True
        try:
            yield self
        finally:
            self.active = False

    def _begin(self, what: str, limit) -> None:
        left = self.deadline - self.now
        self.waits.append((what, limit, left))
        if not _within(limit, 0, left):
            raise AssertionError(f"{what}({_shown(limit)}) with {left!r} s left of the caller's deadline")
        if self.on_wait is not None:
            self.on_wait(what)

    def semaphore(self, slots: int, *, slot_wait: float = 0.0):
        """Its acquire() fails when it does not block, because a non-blocking acquire is not modelled; when every slot is
        taken, because a wait for a free slot is not modelled; and, inside a call, when its limit is shorter than
        slot_wait. Its release() frees a slot, and raises ValueError when no slot is taken."""
        if type(slots) is not int or slots < 0 or not _within(slot_wait, 0, sys.float_info.max):
            raise AssertionError(f"a stand-in of {_shown(slots)} slots and a slot_wait of {_shown(slot_wait)}")
        clock, lock, taken = self, threading.Lock(), [0]

        class Semaphore:
            def acquire(self, blocking=True, timeout=None):
                checked = clock.active
                if checked:
                    clock._begin("acquire", timeout)
                    if slot_wait > timeout:
                        raise AssertionError(f"a slot_wait of {_shown(slot_wait)} s is longer than the acquire's limit")
                if not blocking:
                    raise AssertionError("a non-blocking acquire of the stand-in is not modelled")
                with lock:
                    if taken[0] >= slots:
                        raise AssertionError("every slot of the stand-in is taken: a wait for a free slot is not modelled")
                    taken[0] += 1
                if checked:
                    clock.now += slot_wait
                return True

            def release(self):
                with lock:
                    if taken[0] <= 0:
                        raise ValueError("Semaphore released too many times")
                    taken[0] -= 1

        return Semaphore()

    def assert_each_wait_was_what_was_left(self, *whats: str) -> None:
        """Assert that the waits recorded are ``whats``, in that order, each with a limit that is an int or a float, but not a
        bool, equal to what was left. Equal is exact, so a limit one float step away from what was left fails."""
        shown = [(what, _shown(limit), left) for what, limit, left in self.waits]
        assert [what for what, _, _ in self.waits] == list(whats) and all(_within(limit, left, left) for _, limit, left in self.waits), (
            f"expected the waits {list(whats)}, each for what was left; recorded (what, limit, left): {shown}")
