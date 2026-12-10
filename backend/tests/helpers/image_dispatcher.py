"""Run explicit image-only maintenance under the disposable fixture boundary."""
import os

if os.environ.get("ROUND_ROBIN_IMAGE_PROCESS_FIXTURE") != "1":
    raise RuntimeError("Synthetic image dispatcher requires its explicit test profile")

import pytest
from backend.tests.conftest import PROVIDER_CREDENTIAL_NAMES, _install_network_boundary

if any(os.environ.get(name) for name in PROVIDER_CREDENTIAL_NAMES):
    raise RuntimeError("Synthetic image dispatcher refuses provider credentials")
_BOUNDARY = pytest.MonkeyPatch()
_install_network_boundary(_BOUNDARY)

from round_robin.worker.image_tasks import reconcile_image_operations, dispatch_pending_image_operations
import logging
import signal
import threading


def main():
    # Explicit image-only fixture process; the core dispatcher never publishes
    # optional image work. The fixture supplies its own isolated broker/config.
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    while not stopped.is_set():
        for phase in (reconcile_image_operations, dispatch_pending_image_operations):
            try:
                phase()
            except Exception:
                logging.getLogger(__name__).warning("A synthetic image maintenance phase is unavailable.")
        stopped.wait(float(os.getenv("ROUND_ROBIN_DISPATCH_INTERVAL_SECONDS", "1")))


if __name__ == "__main__":
    main()
