"""The evals suite runs under the repository's offline test profile (backend/tests/conftest.py).

Before collection, IP sockets and name lookups are refused by the same network boundary as the backend suite, and the
real-model flag is removed from the environment; at session start, production provider credentials stop the run. When
one pytest session also collects backend/tests, both profiles are installed, and they refuse the same destinations.
"""

from __future__ import annotations

import os

import pytest

from backend.tests.conftest import PROVIDER_CREDENTIAL_NAMES, REAL_MODEL_FLAG, _install_network_boundary

_BOUNDARY = pytest.MonkeyPatch()


def pytest_configure(config: pytest.Config) -> None:
    _BOUNDARY.delenv(REAL_MODEL_FLAG, raising=False)
    _install_network_boundary(_BOUNDARY)


def pytest_sessionstart(session: pytest.Session) -> None:
    if any(os.environ.get(name) for name in PROVIDER_CREDENTIAL_NAMES):
        raise pytest.UsageError("Offline test profile refuses production provider credentials. Remove credentials before running tests; values are never printed.")


def pytest_unconfigure(config: pytest.Config) -> None:
    _BOUNDARY.undo()
