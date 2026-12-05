"""Completed receipt recovery preserves the authorized logical step tuple."""

from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import socket
from tempfile import TemporaryDirectory

from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.attributes import flag_modified

from backend.tests.test_completed_receipt_recovery import receipt_snapshot
from backend.tests.test_denied_receipt_step_settlement import prepared, provider_for
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from round_robin.database.models import Attempt, Base, Event, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.worker.tasks import execute_step


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network calls forbidden")

    for target, attribute in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                              (socket, "create_connection"), (socket, "getaddrinfo")):
        monkeypatch.setattr(target, attribute, forbidden)


def completed_receipt(factory, tmp_path, monkeypatch, *, original=(0, 0), current=None,
                      timing="after_receipt", outcome="success", legacy=False):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)
    current = original if current is None else current

    def set_tuple(session, logical_tuple):
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        step.round, step.stage_iteration = logical_tuple
        run.configuration = {**run.configuration, "stage_iteration": logical_tuple[1]}

    with factory.begin() as session:
        set_tuple(session, original)
    authorization = {}

    def sent(request):
        with factory.begin() as session:
            authorization["lease"] = session.get(Step, step_id).lease_owner
            deployment, _ = lock_policies(session, "owner_test")
            deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}
            if timing == "during_send":
                set_tuple(session, current)

    adapter = provider_for(factory, step_id, sent, outcome)
    answer = execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    assert answer["status"] == "late_result_fenced" and adapter.calls == 1
    with factory.begin() as session:
        step = session.get(Step, step_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at and attempt.response_json["content_discarded"] is True
        if timing == "after_receipt":
            set_tuple(session, current)
        if legacy:
            attempt.configuration = {key: value for key, value in attempt.configuration.items()
                                     if key not in {"round", "stage_iteration"}}
        # Reconstruct the historical orphan; retain its authenticated receipt.
        step.status, step.error_code = "authorized", None
        step.lease_owner, step.lease_expires_at = authorization["lease"], utcnow() - timedelta(seconds=1)
        for item in session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute")):
            item.status = "done"
        attempt_id = attempt.id
    return run_id, step_id, attempt_id, adapter


def assert_inert_until_deadline(factory, run_id, step_id, attempt_id, adapter):
    with factory() as session:
        before = receipt_snapshot(session, attempt_id)
        step = session.get(Step, step_id)
        lease, logical_tuple = step.lease_owner, (step.round, step.stage_iteration)
        prior_failures = len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed"))))
    for _ in range(2):
        reconcile_once(session_factory=factory)
        execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.lease_owner, step.round, step.stage_iteration) == ("authorized", lease, *logical_tuple)
        assert session.get(Run, run_id).status == "running"
        assert receipt_snapshot(session, attempt_id) == before
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))) == prior_failures
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status == "pending")))
    with factory.begin() as session:
        session.get(Run, run_id).active_started_at = utcnow() - timedelta(minutes=12)
    reconcile_once(session_factory=factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "failed" and run.stop_reason == "active_deadline_exceeded"
        assert receipt_snapshot(session, attempt_id) == before
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        frozen_report = deepcopy(report.content)
        if session.get(Attempt, attempt_id).usage_certainty == "unknown":
            assert report.content["usage"]["unknown_operation_ids"] == [attempt_id]
    reconcile_once(session_factory=factory)
    with factory() as session:
        assert session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one().content == frozen_report
        assert receipt_snapshot(session, attempt_id) == before
    assert adapter.calls == 1


@pytest.mark.parametrize("timing", ["during_send", "after_receipt"])
@pytest.mark.parametrize("current", [(1, 0), (0, 1), (1, 1)])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("outcome", ["success", "unknown_failure"])
def test_mutated_round_or_coordinated_iteration_does_not_recover_receipt(factory, tmp_path, monkeypatch, timing, current, legacy, outcome):
    identity = completed_receipt(factory, tmp_path, monkeypatch, current=current, timing=timing, outcome=outcome, legacy=legacy)
    assert_inert_until_deadline(factory, *identity)


@pytest.mark.parametrize("original", [(0, 0), (1, 0), (0, 1), (1, 1)])
def test_new_receipt_persists_and_recovers_its_original_logical_tuple(factory, tmp_path, monkeypatch, original):
    run_id, step_id, attempt_id, adapter = completed_receipt(factory, tmp_path, monkeypatch, original=original)
    with factory() as session:
        configuration = session.get(Attempt, attempt_id).configuration
        assert (configuration.get("round"), configuration.get("stage_iteration")) == original
        assert type(configuration["round"]) is int and type(configuration["stage_iteration"]) is int
        before = receipt_snapshot(session, attempt_id)
    reconcile_once(session_factory=factory)
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == "failed" and step.lease_owner is None
        assert (step.round, step.stage_iteration) == original
        assert receipt_snapshot(session, attempt_id) == before
    assert adapter.calls == 1


@pytest.mark.parametrize("outcome", ["success", "unknown_failure"])
def test_historical_initial_receipt_without_tuple_metadata_still_recovers(factory, tmp_path, monkeypatch, outcome):
    run_id, step_id, attempt_id, adapter = completed_receipt(factory, tmp_path, monkeypatch, legacy=True, outcome=outcome)
    with factory() as session:
        before = receipt_snapshot(session, attempt_id)
        assert not {"round", "stage_iteration"}.intersection(session.get(Attempt, attempt_id).configuration)
    reconcile_once(session_factory=factory)
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == "failed" and step.lease_owner is None
        assert receipt_snapshot(session, attempt_id) == before
    assert adapter.calls == 1


@pytest.mark.parametrize("original", [(1, 0), (0, 1), (1, 1)])
def test_unsupported_historical_tuple_waits_for_deadline(factory, tmp_path, monkeypatch, original):
    identity = completed_receipt(factory, tmp_path, monkeypatch, original=original, legacy=True)
    assert_inert_until_deadline(factory, *identity)


@pytest.mark.parametrize("damage", ["missing_round", "missing_iteration", "bool_round", "float_iteration", "different_round", "different_iteration"])
def test_partial_or_malformed_persisted_tuple_is_not_legacy_evidence(factory, tmp_path, monkeypatch, damage):
    identity = completed_receipt(factory, tmp_path, monkeypatch)
    with factory.begin() as session:
        attempt = session.get(Attempt, identity[2])
        configuration = {**attempt.configuration, "round": 0, "stage_iteration": 0}
        if damage == "missing_round": configuration.pop("round")
        elif damage == "missing_iteration": configuration.pop("stage_iteration")
        elif damage == "bool_round": configuration["round"] = False
        elif damage == "float_iteration": configuration["stage_iteration"] = 0.0
        elif damage == "different_round": configuration["round"] = 1
        elif damage == "different_iteration": configuration["stage_iteration"] = 1
        attempt.configuration = configuration
        flag_modified(attempt, "configuration")
    assert_inert_until_deadline(factory, *identity)


@settings(max_examples=14, derandomize=True, deadline=None)
@example(current=(1, 0), timing="during_send", outcome="unknown_failure", legacy=False)
@example(current=(0, 1), timing="after_receipt", outcome="success", legacy=True)
@given(current=st.tuples(st.integers(0, 3), st.integers(0, 2)).filter(lambda value: value != (0, 0)),
       timing=st.sampled_from(["during_send", "after_receipt"]),
       outcome=st.sampled_from(["success", "unknown_failure"]), legacy=st.booleans())
def test_changed_logical_tuple_stays_inert_until_deadline_property(current, timing, outcome, legacy):
    # Each generated history owns a fresh database and monkeypatch lifetime.
    with TemporaryDirectory(prefix="rr-fix4-tuple-property-") as directory:
        path = Path(directory)
        engine = create_engine(f"sqlite:///{path / 'property.sqlite'}", connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            example_factory = sessionmaker(engine, expire_on_commit=False)
            with pytest.MonkeyPatch.context() as monkeypatch:
                identity = completed_receipt(example_factory, path, monkeypatch, current=current,
                                             timing=timing, outcome=outcome, legacy=legacy)
                assert_inert_until_deadline(example_factory, *identity)
        finally:
            engine.dispose()
