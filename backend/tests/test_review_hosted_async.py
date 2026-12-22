"""A login request held inside its database work must not stop an unrelated request.

The test asserts an order of events, not a speed: /health answers while the login is still held, and the login
finishes only after the test releases it. Its only time limits are hang guards (backend/tests/hang_guard.py).
"""
import asyncio
import threading

import httpx
from fastapi.responses import RedirectResponse
import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from backend.tests.test_hosted import hosted
from round_robin.security.hosted import OpaqueLoginState


@pytest.mark.parametrize('phase', ['_reserve', '_save'])
def test_login_database_wait_never_stops_an_unrelated_asgi_request(hosted, monkeypatch, phase):
    loop_threads, held_threads = [], []
    held, release, ended = threading.Event(), threading.Event(), threading.Event()
    original = getattr(OpaqueLoginState, phase)
    def contended(*args):
        held_threads.append(threading.get_ident())
        if held_threads[-1] in loop_threads:
            # Held on the event loop's own thread, the test could never release it: fail now, not at the hang guard.
            raise AssertionError(f"OpaqueLoginState.{phase} ran on the event loop's thread")
        held.set()
        try:
            assert release.wait(HANG_GUARD_SECONDS), 'the test never released the held login'
        finally:
            ended.set()
        return original(*args)
    monkeypatch.setattr(OpaqueLoginState, phase, contended)
    class LocalOIDC:
        async def authorize_redirect(self, request, redirect):
            return RedirectResponse('https://identity.example/synthetic')
    hosted.state.oidc = LocalOIDC()
    async def run():
        loop_threads.append(threading.get_ident())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=hosted), base_url='https://app.example') as client:
            login = asyncio.create_task(client.get('/auth/login'))
            async def until_held():
                while not held.is_set():
                    if login.done():
                        login.result()  # Re-raises why the login ended, such as a hold on the event loop's thread.
                        raise AssertionError('the login finished without reaching its database work')
                    await asyncio.sleep(.005)
            try:
                await asyncio.wait_for(until_held(), HANG_GUARD_SECONDS)
                health = await asyncio.wait_for(client.get('/health'), HANG_GUARD_SECONDS)
                assert health.status_code == 200
                # The order this test exists for: /health answered while the login was still held.
                assert not ended.is_set() and not login.done(), 'the login hold ended before /health answered'
            finally:
                release.set()
            assert (await asyncio.wait_for(login, HANG_GUARD_SECONDS)).status_code == 307
        assert ended.is_set() and loop_threads[0] not in held_threads
    asyncio.run(run())
