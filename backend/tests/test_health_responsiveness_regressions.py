"""/health answers without waiting for a worker thread while the only one is busy, and checks a configured provider off
the event loop.

Both tests assert an order of events, not a speed. Their only time limits are hang guards (backend/tests/hang_guard.py).
"""
import asyncio
from dataclasses import replace
import threading

import anyio.to_thread
import httpx

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from backend.tests.test_hosted import hosted_settings
from round_robin.app import create_app


def test_unconfigured_health_remains_available_when_workers_are_busy(tmp_path):
    settings = replace(hosted_settings(tmp_path), provider_config_file=None)
    app = create_app(f"sqlite:///{tmp_path / 'health.db'}", settings=settings, initialize=True)
    entered, release, ended = threading.Event(), threading.Event(), threading.Event()

    def occupy_worker():
        entered.set()
        try:
            assert release.wait(HANG_GUARD_SECONDS), "the test never released the worker thread"
        finally:
            ended.set()

    async def run():
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 1
        worker = asyncio.create_task(anyio.to_thread.run_sync(occupy_worker))
        try:
            async def until_occupied():
                while not entered.is_set():
                    assert not worker.done(), "the worker thread ended before it was occupied"
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(until_occupied(), HANG_GUARD_SECONDS)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.example") as client:
                health = asyncio.create_task(client.get("/health"))

                async def until_answered():
                    while not health.done():
                        # The only worker thread is taken: /health must never wait for one.
                        assert limiter.statistics().tasks_waiting == 0, "/health waited for a worker thread"
                        await asyncio.sleep(0.005)

                try:
                    await asyncio.wait_for(until_answered(), HANG_GUARD_SECONDS)
                finally:
                    health.cancel()
                response = health.result()
            assert response.status_code == 200
            assert response.json()["paid_access_configured"] is False
            # The order this test exists for: /health answered while the only worker thread was still occupied.
            assert not ended.is_set() and not worker.done(), "the worker thread was released before /health answered"
        finally:
            release.set()
            await asyncio.wait({worker}, timeout=HANG_GUARD_SECONDS)
        worker.result()

    asyncio.run(run())


def test_configured_health_checks_provider_off_the_event_loop(tmp_path, monkeypatch):
    from round_robin.api import preflight

    settings = replace(hosted_settings(tmp_path), provider_config_file=tmp_path / "provider.json")
    app = create_app(f"sqlite:///{tmp_path / 'configured-health.db'}", settings=settings, initialize=True)
    entered, release = threading.Event(), threading.Event()
    loop_threads, worker_threads = [], []

    def blocked_configuration(configuration, mode):
        worker_threads.append(threading.get_ident())
        if worker_threads[-1] in loop_threads:
            # Held on the event loop's own thread, the test could never release it: fail now, not at the hang guard.
            raise AssertionError("the provider check ran on the event loop's thread")
        entered.set()
        assert release.wait(HANG_GUARD_SECONDS), "the test never released the provider check"
        return {"funded": True}

    monkeypatch.setattr(preflight, "run_configuration", blocked_configuration)

    async def run():
        loop_threads.append(threading.get_ident())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.example") as client:
            request = asyncio.create_task(client.get("/health"))
            try:
                async def until_checking():
                    # The event loop keeps running this coroutine while the provider check is held.
                    while not entered.is_set():
                        if request.done():
                            request.result()  # Re-raises why /health ended, such as a check on the event loop's thread.
                            raise AssertionError("/health answered without checking the provider")
                        await asyncio.sleep(0.005)

                await asyncio.wait_for(until_checking(), HANG_GUARD_SECONDS)
                assert not request.done()
                assert len(worker_threads) == 1
                assert worker_threads[0] != loop_threads[0]
            finally:
                release.set()
            response = await asyncio.wait_for(request, HANG_GUARD_SECONDS)
            assert response.status_code == 200
            assert response.json()["paid_access_configured"] is True

    asyncio.run(run())
