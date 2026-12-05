"""A failed recovery proof keeps the known gate and original checkpoint."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import json
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, SessionTransaction, sessionmaker

import round_robin.app
from backend.tests.test_durability_recovery_atomicity import setup, policy, snapshot
from round_robin.database.models import Base, PolicyBucket
from round_robin.dispatcher.service import dispatch_once
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run


@contextmanager
def _case(parent, monkeypatch):
    with TemporaryDirectory(prefix="clear-proof-", dir=parent) as name:
        directory = Path(name)
        engine = create_engine(f"sqlite:///{directory / 'native.sqlite'}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False)
        try:
            with monkeypatch.context() as patch:
                clock, artifacts, control, run_id = setup(factory, directory, patch)
                yield factory, artifacts, control, run_id, clock, patch
        finally:
            engine.dispose()


def _record(factory, artifacts, control, patch, recording):
    class UnavailableDatabase:
        def begin(self):
            raise OperationalError("synthetic independent recording outage", {}, Exception("synthetic"))

    real_sync = durability._sync_directory

    def unavailable(path):
        if Path(path) == control.parent:
            raise OSError(errno.EMFILE, "synthetic marker acquisition exhaustion")
        return real_sync(path)

    with patch.context() as injection:
        if recording == "db_only":
            injection.setattr(durability, "_sync_directory", unavailable)
        owner = UnavailableDatabase() if recording == "marker_only" else factory
        recorded = durability.mark_failure(owner, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control)
    assert recorded is True
    assert durability.marker_pending(artifacts, control_directory=control) is (recording != "db_only")
    assert bool(policy(factory).get("durability_compromised")) is (recording != "marker_only")


CASES = [(recording, phase) for recording in ("both", "marker_only", "db_only") for phase in ("final_sync", "commit_denial")] + [(recording, "partial_unlink") for recording in ("both", "marker_only")]


@pytest.mark.parametrize("recording,phase", CASES)
def test_known_gate_survives_native_clear_proof_and_commit_boundaries(tmp_path, monkeypatch, recording, phase):
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        original = snapshot(factory, run_id)
        clock.seconds = 13
        _record(factory, artifacts, control, patch, recording)
        if phase == "partial_unlink":
            clock.seconds = 17
            _record(factory, artifacts, control, patch, recording)
        marker_bytes = {path.name: path.read_bytes() for path, _ in durability._markers(control)}
        progress, observations, published_during = [], [], []
        real_sync, real_unlink = durability._sync_directory, Path.unlink
        real_commit, real_rollback = SessionTransaction.commit, SessionTransaction.rollback
        injected = []

        def observe(label):
            committed = policy(factory)
            marker = durability.marker_pending(artifacts, control_directory=control)
            published = []
            dispatch_once(session_factory=factory, sender=lambda *args: published.append(args))
            observations.append({"phase": label, "policy": committed, "marker": marker, "published": published})
            published_during.extend(published)

        def syncing(path):
            if phase == "final_sync" and Path(path) == control and not list(control.glob("failure_*.json")) and not injected:
                injected.append(True)
                progress.append("native_empty_control_directory_sync_attempted")
                observe("final_sync")
                raise OSError(errno.EIO, "synthetic final directory proof failure")
            return real_sync(path)

        def unlinking(path, *args, **kwargs):
            target = path.parent == control and path.name.startswith("failure_")
            if phase == "partial_unlink" and target and not injected:
                if not progress:
                    result = real_unlink(path, *args, **kwargs)
                    progress.append("first_original_marker_really_unlinked")
                    observe("partial_unlink")
                    return result
                injected.append(True)
                progress.append("second_original_marker_unlink_failed")
                raise OSError(errno.EACCES, "synthetic second marker unlink failure")
            return real_unlink(path, *args, **kwargs)

        def committing(transaction, *args, **kwargs):
            subjects = [row for row in transaction.session.identity_map.values() if isinstance(row, PolicyBucket) and row.key == "deployment"]
            clearing = subjects and subjects[0].metadata_json.get("durability_compromised") is False
            if phase == "commit_denial" and transaction.parent is None and transaction.session.info.get("artifact_directory") == artifacts and clearing and not injected:
                injected.append(True)
                progress.append("clearing_transaction_commit_attempted")
                observe("commit_denial")
                raise OperationalError("synthetic clear commit unavailable", {}, Exception("synthetic"))
            return real_commit(transaction, *args, **kwargs)

        def rolling_back(transaction, *args, **kwargs):
            target = phase == "commit_denial" and transaction.parent is None and transaction.session.info.get("artifact_directory") == artifacts and bool(injected)
            result = real_rollback(transaction, *args, **kwargs)
            if target:
                progress.append("real_clearing_transaction_rollback_completed")
            return result

        caught = None
        clock.seconds = 613
        with patch.context() as injection:
            injection.setattr(durability, "_sync_directory", syncing)
            injection.setattr(Path, "unlink", unlinking)
            injection.setattr(SessionTransaction, "commit", committing)
            injection.setattr(SessionTransaction, "rollback", rolling_back)
            try:
                durability.storage_check(factory, artifacts, clear=True, control_directory=control)
            except Exception as error:
                caught = error
        expected = {"final_sync": ["native_empty_control_directory_sync_attempted"], "partial_unlink": ["first_original_marker_really_unlinked", "second_original_marker_unlink_failed"], "commit_denial": ["clearing_transaction_commit_attempted", "real_clearing_transaction_rollback_completed"]}[phase]
        assert injected == [True] and progress == expected, {"invalid_schedule": progress, "error": repr(caught)}
        assert caught is not None
        # These are actual native observations made while the proof/commit is
        # unfinished, not a later reclose after publication was briefly possible.
        assert all(item["marker"] or item["policy"].get("durability_compromised") for item in observations), observations
        assert published_during == [], observations
        final_policy = policy(factory)
        assert durability.marker_pending(artifacts, control_directory=control) or final_policy.get("durability_compromised")
        assert final_policy["spending_locked"]
        assert {path.name: path.read_bytes() for path, _ in durability._markers(control)} == marker_bytes
        published_after = []
        dispatch_once(session_factory=factory, sender=lambda *args: published_after.append(args))
        assert published_after == []
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        state = snapshot(factory, run_id)
        assert state["status"] == "running" and state["seconds"] == 13 and not state["invalid"], state
        assert state["authority"] == original["authority"] and state["attempts"] == 0
        clock.seconds = 614
        assert durability.storage_check(factory, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
        assert not durability.marker_pending(artifacts, control_directory=control)
        assert policy(factory)["durability_compromised"] is False
        assert policy(factory)["spending_locked"]
        eligible = []
        dispatch_once(session_factory=factory, sender=lambda *args: eligible.append(args))
        assert eligible, "the same native outboxes must publish after a successful proof"


def save(label, facts):
    if not os.environ.get("REVIEW_ADVERSE_SNAPSHOTS"):
        return
    directory = Path(os.environ["REVIEW_ADVERSE_SNAPSHOTS"])
    (directory / (label + ".json")).write_text(json.dumps(facts, indent=2, default=str) + "\n")


def test_actual_clear_commit_then_lost_ack_keeps_gate_and_blocks_publication(tmp_path, monkeypatch):
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        original = snapshot(factory, run_id)
        clock.seconds = 13
        _record(factory, artifacts, control, patch, 'both')
        marker_bytes = {path.name: path.read_bytes().decode() for path, _ in durability._markers(control)}
        progress, observations, injected = [], [], []
        real_commit = SessionTransaction.commit

        def committing(transaction, *args, **kwargs):
            rows = [row for row in transaction.session.identity_map.values() if isinstance(row, PolicyBucket) and row.key == 'deployment']
            target = transaction.parent is None and transaction.session.info.get('artifact_directory') == artifacts and rows and rows[0].metadata_json.get('durability_compromised') is False and not injected
            result = real_commit(transaction, *args, **kwargs)
            if target:
                injected.append(True)
                progress.append('actual_clear_commit_completed')
                try:
                    progress.append('synthetic_lost_ack_raised')
                    raise OperationalError('synthetic lost clear acknowledgement', {}, Exception('synthetic'))
                except OperationalError:
                    progress.append('lost_ack_caught_for_native_observation')
                    published = []
                    committed = policy(factory)
                    marker = durability.marker_pending(artifacts, control_directory=control)
                    dispatch_once(session_factory=factory, sender=lambda *args: published.append(args))
                    observations.append({'policy': committed, 'marker': marker, 'published': published})
                    raise
            return result

        clock.seconds = 613
        caught = None
        with patch.context() as injection:
            injection.setattr(SessionTransaction, 'commit', committing)
            try:
                durability.storage_check(factory, artifacts, clear=True, control_directory=control)
            except Exception as error:
                caught = error
        after = policy(factory)
        markers_after = {path.name: path.read_bytes().decode() for path, _ in durability._markers(control)}
        published_after = []
        dispatch_once(session_factory=factory, sender=lambda *args: published_after.append(args))
        state = snapshot(factory, run_id)
        facts = {'progress': progress, 'observations': observations, 'caught': type(caught).__name__ if caught else None, 'after_policy': after, 'markers_before': marker_bytes, 'markers_after': markers_after, 'published_after': published_after, 'original': original, 'run': state}
        save('lost-ack', facts)
        assert injected == [True] and progress == ['actual_clear_commit_completed', 'synthetic_lost_ack_raised', 'lost_ack_caught_for_native_observation'], facts
        assert caught is not None
        assert observations[0]['marker'] or observations[0]['policy'].get('durability_compromised'), facts
        assert observations[0]['published'] == published_after == [], facts
        assert markers_after == marker_bytes, facts
        assert state['authority'] == original['authority'] and state['attempts'] == 0


def test_reader_started_before_db_only_clear_cannot_publish_in_lost_ack_interval(tmp_path, monkeypatch):
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        original = snapshot(factory, run_id)
        clock.seconds = 13
        _record(factory, artifacts, control, patch, 'db_only')
        probe_seen, resume_reader = threading.Event(), threading.Event()
        ack_pending, finish_clear = threading.Event(), threading.Event()
        progress, reader_observations, ack_observations, published, errors = [], [], [], [], []
        real_pending, real_commit, real_scalar = durability.marker_pending, SessionTransaction.commit, Session.scalar
        initial = []

        def wait_for_reader(label, closed):
            if not initial:
                initial.append({"phase": label, "closed": closed})
                progress.append("native_reader_first_gate_observed")
                probe_seen.set()
                if not resume_reader.wait(10):
                    errors.append("reader release timed out")
                    raise RuntimeError(errors[-1])

        def pending(*args, **kwargs):
            result = real_pending(*args, **kwargs)
            if threading.current_thread().name.startswith("reader-before-clear"):
                reader_observations.append(result)
                wait_for_reader("filesystem_before_policy", result)
            return result

        def scalar(session, *args, **kwargs):
            result = real_scalar(session, *args, **kwargs)
            if threading.current_thread().name.startswith("reader-before-clear") and isinstance(result, PolicyBucket) and result.key == "deployment":
                wait_for_reader("database_before_filesystem", bool(result.metadata_json.get("dispatch_locked")))
            return result

        def committing(transaction, *args, **kwargs):
            rows = [row for row in transaction.session.identity_map.values() if isinstance(row, PolicyBucket) and row.key == 'deployment']
            target = threading.current_thread().name.startswith('clear-after-reader') and transaction.parent is None and rows and rows[0].metadata_json.get('durability_compromised') is False
            result = real_commit(transaction, *args, **kwargs)
            if target:
                progress.append('real_clear_commit_completed')
                try:
                    progress.append('synthetic_lost_ack_raised')
                    raise OperationalError('synthetic reader-schedule lost acknowledgement', {}, Exception('synthetic'))
                except OperationalError:
                    ack_observations.append({'policy': policy(factory), 'marker': real_pending(artifacts, control_directory=control)})
                    ack_pending.set()
                    if not finish_clear.wait(10):
                        errors.append('clear release timed out')
                        raise RuntimeError(errors[-1])
                    raise
            return result

        def clearing():
            try:
                result = durability.storage_check(factory, artifacts, clear=True, control_directory=control)
            except Exception as error:
                return {'caught': type(error).__name__, 'message': str(error)}
            return {'result': result}

        clock.seconds = 613
        with patch.context() as injection:
            injection.setattr(durability, 'marker_pending', pending)
            injection.setattr(SessionTransaction, 'commit', committing)
            injection.setattr(Session, 'scalar', scalar)
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='reader-before-clear') as readers, ThreadPoolExecutor(max_workers=1, thread_name_prefix='clear-after-reader') as writers:
                first = readers.submit(dispatch_once, session_factory=factory, sender=lambda *args: published.append(args))
                try:
                    assert probe_seen.wait(10), 'invalid reader schedule: native gate probe was not reached'
                    clear = writers.submit(clearing)
                    assert ack_pending.wait(10), 'invalid reader schedule: actual clear commit/lost acknowledgement was not reached'
                    resume_reader.set()
                    count = first.result(timeout=10)
                    later = readers.submit(dispatch_once, session_factory=factory, sender=lambda *args: published.append(args))
                    count += later.result(timeout=10)
                    progress.append('native_reader_completed_before_clear_unwinds')
                finally:
                    resume_reader.set()
                    finish_clear.set()
                outcome = clear.result(timeout=10)
        published_after = []
        dispatch_once(session_factory=factory, sender=lambda *args: published_after.append(args))
        state = snapshot(factory, run_id)
        final = policy(factory)
        facts = {'progress': progress, 'reader_gate_results': reader_observations, 'initial_reader_observation': initial, 'ack_observations': ack_observations, 'published_during': published, 'published_count': count, 'published_after': published_after, 'clear_outcome': outcome, 'policy_after': final, 'marker_after': durability.marker_pending(artifacts, control_directory=control), 'original': original, 'run': state, 'errors': errors}
        save('reader-before-clear', facts)
        assert errors == [] and len(ack_observations) == 1, facts
        assert 'real_clear_commit_completed' in progress and 'synthetic_lost_ack_raised' in progress
        assert published == published_after == [] and count == 0, facts
        assert facts['marker_after'] or final.get('durability_compromised'), facts
        assert state['authority'] == original['authority'] and state['attempts'] == 0 and state['seconds'] == 13


@pytest.mark.parametrize("present", [False, True])
def test_marker_reader_does_not_create_control_lock_files(tmp_path, present):
    control = tmp_path / "control"
    control.mkdir()
    if present:
        (control / "failure_native.json").write_text(json.dumps({"code": "artifact_storage_failed", "timestamp": "2026-01-01T00:00:00+00:00"}))
    before = {path.name: path.read_bytes() for path in control.iterdir()}
    assert durability.marker_pending(tmp_path / "artifacts", control_directory=control) is present
    assert {path.name: path.read_bytes() for path in control.iterdir()} == before


def test_marker_only_snapshot_excludes_writer_until_scan_finishes(tmp_path, monkeypatch):
    import fcntl
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        clock.seconds = 13
        _record(factory, artifacts, control, patch, "marker_only")
        entered, release = threading.Event(), threading.Event()
        progress, errors = [], []
        real_markers = durability._markers

        def markers(path):
            if threading.current_thread().name.startswith("marker-snapshot-reader"):
                progress.append("actual_marker_scan_entered")
                entered.set()
                if not release.wait(10):
                    errors.append("snapshot release timed out")
                    raise RuntimeError(errors[-1])
            return real_markers(path)

        with patch.context() as injection:
            injection.setattr(durability, "_markers", markers)
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="marker-snapshot-reader") as readers:
                pending = readers.submit(durability.marker_pending, artifacts, control_directory=control)
                try:
                    assert entered.wait(10), "invalid marker snapshot schedule"
                    descriptor = os.open(control / ".lock", os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                    writer_entered = False
                    try:
                        try:
                            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            writer_entered = True
                        except BlockingIOError:
                            pass
                    finally:
                        os.close(descriptor)
                finally:
                    release.set()
                observed = pending.result(timeout=10)
        assert progress == ["actual_marker_scan_entered"] and errors == []
        assert observed is True
        assert writer_entered is False, "a recovery writer crossed the unfinished marker snapshot"
        descriptor = os.open(control / ".lock", os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)


@pytest.mark.parametrize("concurrent", ["unrelated_policy", "new_active_gate"])
def test_lost_ack_restore_preserves_concurrent_policy_and_new_gate(tmp_path, monkeypatch, concurrent):
    from round_robin import ops
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        original = snapshot(factory, run_id)
        clock.seconds = 13
        _record(factory, artifacts, control, patch, "both")
        progress, observed, injected = [], [], []
        real_commit, real_open = SessionTransaction.commit, os.open
        patch.setattr(ops, "utcnow", clock)

        def opening(path, flags, *args, **kwargs):
            if Path(path) == control / ".lock" and flags & os.O_RDWR:
                progress.append("new_fault_native_lock_acquisition_failed")
                raise OSError(errno.EMFILE, "synthetic independent marker acquisition exhaustion")
            return real_open(path, flags, *args, **kwargs)

        def committing(transaction, *args, **kwargs):
            rows = [row for row in transaction.session.identity_map.values() if isinstance(row, PolicyBucket) and row.key == "deployment"]
            target = transaction.parent is None and rows and rows[0].metadata_json.get("durability_compromised") is False and not injected
            result = real_commit(transaction, *args, **kwargs)
            if target:
                injected.append(True)
                progress.append("real_clear_commit_completed")
                if concurrent == "unrelated_policy":
                    ops.set_policy_flag(factory, name="draining", value=True)
                    ops.set_policy_flag(factory, name="dispatch_locked", value=True)
                    # Bookkeeping preservation only: this calls the native
                    # record API and does not claim generation of a backup.
                    durability.record_backup(factory, "b" * 64)
                    progress.append("native_operator_fields_and_backup_bookkeeping_committed")
                else:
                    clock.seconds = 623
                    with patch.context() as failure:
                        failure.setattr(os, "open", opening)
                        saved = durability.mark_failure(factory, "backup_failed", artifact_directory=artifacts, control_directory=control)
                    observed.append({"new_fault_recorded": saved})
                    progress.append("native_new_db_only_gate_committed")
                observed.append({"before_restore": policy(factory)})
                raise OperationalError("synthetic clear lost acknowledgement after concurrent update", {}, Exception("synthetic"))
            return result

        clock.seconds = 613
        caught = None
        with patch.context() as injection:
            injection.setattr(SessionTransaction, "commit", committing)
            try:
                durability.storage_check(factory, artifacts, clear=True, control_directory=control)
            except Exception as error:
                caught = error
        final = policy(factory)
        state = snapshot(factory, run_id)
        facts = {"progress": progress, "observed": observed, "policy": final, "run": state, "caught": type(caught).__name__ if caught else None}
        save("concurrent-" + concurrent, facts)
        assert injected == [True] and caught is not None
        before_restore = observed[-1]["before_restore"]
        if concurrent == "new_active_gate":
            assert observed[0] == {"new_fault_recorded": True}
            assert final == before_restore, facts
            assert final["backup_failure_unresolved"] and final["durability_failure_code"] == "backup_failed"
        else:
            assert final["version"] > before_restore["version"]
            for key in ("draining", "operator_action", "last_verified_backup_at", "last_verified_backup_hash", "backup_failure_unresolved"):
                assert final[key] == before_restore[key], facts
            assert final["durability_prior_dispatch_locked"] is True
        assert final["durability_compromised"] and final["dispatch_locked"] and final["spending_locked"]
        assert state["authority"] == original["authority"] and state["attempts"] == 0 and state["seconds"] == 13
