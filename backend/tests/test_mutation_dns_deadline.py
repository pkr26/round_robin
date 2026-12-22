"""A slow public resolver must remain bounded without blocking process exit."""

import socket
import threading

from backend.tests.controlled_clock import ControlledClock
from backend.tests.hang_guard import FETCH_GUARD_SECONDS, HANG_GUARD_SECONDS
from round_robin.research import fetcher


def test_dns_worker_can_finish_within_deadline_and_is_daemon(monkeypatch):
    """The resolver answers while the caller waits for it, and the caller waits for exactly what is left of its deadline
    after a wait for a DNS slot, on a clock the test controls (backend/tests/controlled_clock.py). The resolver thread is a
    daemon."""
    release = threading.Event()
    daemon_states = []

    def resolve(*args, **kwargs):
        daemon_states.append(threading.current_thread().daemon)
        assert release.wait(HANG_GUARD_SECONDS), "the caller never waited for its resolver"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 443))]

    clock = ControlledClock(monkeypatch, fetcher)
    # A DNS slot takes a quarter of a second on the clock, so what is left for the resolver is less than the timeout.
    monkeypatch.setattr(fetcher, "_DNS_CAPACITY", clock.semaphore(2, slot_wait=.25))
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    # The resolver answers only once the caller waits for it: an order, not a delay.
    clock.on_wait = lambda what: release.set() if what == "Event.wait" else None
    try:
        with clock.call(clock.now + FETCH_GUARD_SECONDS):
            assert fetcher.public_addresses("evidence.invalid", timeout=FETCH_GUARD_SECONDS) == ["93.184.216.34"]
        clock.assert_each_wait_was_what_was_left("acquire", "Event.wait")
        assert daemon_states == [True]
    finally:
        release.set()
        for resolver in clock.threads:
            resolver.join(HANG_GUARD_SECONDS)
            assert not resolver.is_alive()


def test_dns_accepts_the_maximum_supported_deadline(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 443))],
    )
    assert fetcher.public_addresses("evidence.invalid", timeout=30) == ["93.184.216.34"]
