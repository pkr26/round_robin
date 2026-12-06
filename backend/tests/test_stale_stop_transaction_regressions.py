"""Transaction faults roll back stale Stop and preserve original UUID retry."""

from copy import deepcopy

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_orchestration import drain
from round_robin.database.models import (
    Attempt,
    BudgetOperation,
    Command,
    Event,
    Outbox,
    ReportVersion,
    Run,
    Step,
)
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run


def all_rows(factory):
    saved = {}
    with factory() as session:
        for model in (
            Run,
            Step,
            Event,
            Outbox,
            Command,
            BudgetOperation,
            ReportVersion,
            Attempt,
        ):
            table = model.__table__
            saved[model.__name__] = deepcopy(
                list(
                    session.execute(
                        select(table).order_by(*table.primary_key.columns)
                    ).mappings()
                )
            )
    return saved


def admitted(client, app):
    run = start(client, create(client)).json()
    with app.state.session_factory.begin() as session:
        advance_run(session, lock_work_run(session, run["id"]))
    assert client.get(f"/api/runs/{run['id']}").json()["version"] > run["version"]
    return run


@pytest.mark.parametrize("failure_point", ["first_flush", "receipt_commit"])
def test_stale_stop_transaction_failure_rolls_back_and_same_uuid_can_retry(
    application, client, failure_point
):
    factory = application.state.session_factory
    run = admitted(client, application)
    body = command(expected_run_version=run["version"])
    before = all_rows(factory)
    failures = []

    def inject(session, *args):
        relevant = (
            any(
                isinstance(row, Event) and row.event_type == "run.cancel_requested"
                for row in session.new
            )
            if failure_point == "first_flush"
            else any(
                isinstance(row, Command) and row.command_type == "cancel"
                for row in session.new
            )
        )
        if relevant:
            failures.append(failure_point)
            raise OperationalError(
                "PRIVATE_CANCEL_TRANSACTION", {}, Exception("synthetic")
            )

    hook = "before_flush" if failure_point == "first_flush" else "before_commit"
    event.listen(factory, hook, inject)
    try:
        failed = client.post(f"/api/runs/{run['id']}/cancel", json=body)
    finally:
        event.remove(factory, hook, inject)
    assert failures == [failure_point]
    assert (
        failed.status_code == 503
        and failed.json()["error"]["command_outcome"] == "unknown"
    )
    assert "PRIVATE_CANCEL_TRANSACTION" not in failed.text
    assert all_rows(factory) == before
    lookup = client.get(f"/api/commands/{body['command_id']}")
    assert (
        lookup.status_code == 404
        and lookup.json()["error"]["code"] == "command_not_observed"
    )
    stopped = client.post(f"/api/runs/{run['id']}/cancel", json=body)
    assert stopped.status_code == 200 and stopped.json()["status"] == "cancel_requested"
    assert (
        client.get(f"/api/commands/{body['command_id']}").json()["outcome"]
        == "committed"
    )
    drain(factory)
    final = all_rows(factory)
    assert client.get(f"/api/runs/{run['id']}").json()["status"] == "cancelled"
    assert not final["Attempt"]
    assert (
        client.post(f"/api/runs/{run['id']}/cancel", json=body).json() == stopped.json()
    )
    assert all_rows(factory) == final
