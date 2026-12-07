"Independent JSON SQL authority tests on disposable PostgreSQL."

import pytest

from backend.tests.integration.test_postgres_api import (
    postgres_app as postgres_app,  # noqa: PLC0414 - pytest fixture re-export
)
from backend.tests.test_execution_mode_adversarial import (
    test_cancel_cleanup_stays_publishable_for_unknown_saved_mode as check_cleanup,
)
from backend.tests.test_execution_mode_adversarial import (
    test_many_paused_heads_sender_failure_and_resume_keep_progress_and_attempt_identity as check_progress,
)
from backend.tests.test_execution_mode_adversarial import (
    test_publisher_json_modes_match_exact_runtime_authority as check_modes,
)


@pytest.mark.parametrize("process_mode", ["simulated", "live"])
@pytest.mark.parametrize(
    "saved_mode",
    ["missing", "simulated", "live", "Live", "live ", "", None, False, 1, [], {}],
)
def test_postgres_exact_typed_json_authority(
    postgres_app, monkeypatch, process_mode, saved_mode
):
    check_modes(
        postgres_app.state.session_factory, monkeypatch, process_mode, saved_mode
    )


def test_postgres_paused_cohort_progress_with_sender_fault_and_restore(
    postgres_app, monkeypatch
):
    check_progress(postgres_app.state.session_factory, monkeypatch)


def test_postgres_unknown_saved_mode_does_not_block_cancel_cleanup(
    postgres_app, monkeypatch
):
    check_cleanup(postgres_app.state.session_factory, monkeypatch)
