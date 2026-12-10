"""Persist a closed write/dispatch gate after storage or backup failure."""
import logging
import json
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
import fcntl
import os
from pathlib import Path
import shutil
import stat
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.models import ExportRecord, utcnow
from round_robin.database.services import lock_policies
from round_robin.reports.storage import ArtifactStore
from round_robin.storage_failures import DurableStorageFailure, durable_storage_write, preserve_storage_failure


def control_path(artifact_directory: Path, control_directory: Path | None = None) -> Path:
    configured = control_directory or os.environ.get("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY")
    return Path(configured) if configured else Path(artifact_directory).parent / "durability-control"


@contextmanager
def _closing_descriptor(descriptor):
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _sync_directory(path):
    with _closing_descriptor(os.open(path, os.O_RDONLY)) as descriptor:
        os.fsync(descriptor)


def _prove_directory_sync(path):
    with durable_storage_write():
        descriptor = os.open(path, os.O_RDONLY)
    with preserve_storage_failure() as remember, _closing_descriptor(descriptor):
        with remember(), durable_storage_write():
            os.fsync(descriptor)


@contextmanager
def _marker_lock(directory, *, exclusive=True, protect_setup=False):
    write = durable_storage_write if protect_setup else nullcontext
    with write():
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if protect_setup:
        _prove_directory_sync(directory.parent)
    else:
        _sync_directory(directory.parent)
    with write():
        descriptor = os.open(directory / ".lock", os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _marker_publication_lock(directory, *, observing=False):
    """Track failure writers until their independent timestamp is durable."""
    flags = getattr(os, "O_NOFOLLOW", 0) | os.O_NONBLOCK
    if observing:
        flags |= os.O_RDONLY
    else:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags |= os.O_RDWR | os.O_CREAT
    descriptor = os.open(directory / ".publishing", flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Durability publication lock is not a regular file")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB if observing else fcntl.LOCK_SH)
        yield
    finally:
        try:
            os.close(descriptor)
        except OSError:
            logging.getLogger(__name__).warning("Durability publication lock release could not be confirmed")


def _markers(directory):
    try:
        try:
            with os.scandir(directory) as items:
                files = [directory / item.name for item in items if item.name.startswith("failure_") and item.name.endswith(".json")]
        except FileNotFoundError:
            files = []
        if len(files) > 10000:
            raise ValueError("Durability marker count requires operator review")
        entries = []
        for path in files:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("Durability marker requires operator review")
                with os.fdopen(descriptor, "rb") as stream:
                    descriptor = None
                    raw = stream.read(1025)
                if len(raw) > 1024:
                    raise ValueError("Durability marker requires operator review")
                data = json.loads(raw)
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            if set(data) != {"code", "timestamp"} or data["code"] not in {"artifact_storage_failed", "backup_failed"}:
                raise ValueError("Durability marker requires operator review")
            datetime.fromisoformat(data["timestamp"])
            entries.append((path, data))
        return entries
    except OSError:
        raise ValueError("Durability control storage could not be inspected") from None


def marker_snapshot(directory):
    """Return the blocked state, readable markers, and writer contention."""
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(directory / ".lock", flags)
    except FileNotFoundError:
        markers = _markers(directory)
        if markers:
            return True, markers, False
        # A clear creates its lock before removing any marker. If that lock
        # appeared during the unlocked scan, rescan while sharing it below.
        try:
            descriptor = os.open(directory / ".lock", flags)
        except FileNotFoundError:
            return False, [], False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return True, [], False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            try:
                markers = _markers(directory)
            except (ValueError, OSError, TypeError, KeyError):
                # A writer may have removed a marker during the unlocked scan.
                markers = []
            return True, markers, True
        markers = _markers(directory)
        return bool(markers), markers, False
    finally:
        os.close(descriptor)


def marker_cutoff_snapshot(directory, *, database_gate=False):
    """Read visible anchors and detect a writer with an unpublished cutoff."""
    blocked, markers, contended = marker_snapshot(directory)
    try:
        with _marker_publication_lock(directory, observing=True):
            # Publication may have finished since the first scan. Rescan
            # without allowing another failure writer to start publishing.
            current = _markers(directory)
    except BlockingIOError:
        return blocked, markers, True
    except FileNotFoundError:
        # A gate from an earlier process may predate this phase lock.
        return blocked, markers, contended
    except (ValueError, OSError, TypeError, KeyError):
        return blocked, markers, blocked or database_gate
    if not blocked and current:
        # A first marker became visible after the initial scan. Its cutoff
        # needs a fresh clock observation before a run can be frozen.
        return True, markers, True
    return blocked, current, contended and not current


def _marker_control_path(artifact_directory=None, *, control_directory=None, session=None):
    if artifact_directory is None:
        from round_robin.configuration import settings
        artifact_directory = session.info.get("artifact_directory", settings.artifact_directory) if session is not None else settings.artifact_directory
    if session is not None:
        control_directory = control_directory or session.info.get("durability_control_directory")
    return control_path(artifact_directory, control_directory)


def marker_pending(artifact_directory=None, *, control_directory=None, session=None):
    try:
        directory = _marker_control_path(artifact_directory, control_directory=control_directory, session=session)
        blocked, _, _ = marker_snapshot(directory)
        return blocked
    except (ValueError, OSError, TypeError, KeyError):
        return True


def authorization_marker_state(artifact_directory=None, *, session=None):
    """Return a confirmed closure or an unresolved publication for unsent work."""
    try:
        directory = _marker_control_path(artifact_directory, session=session)
        blocked, markers, cutoff_pending = marker_cutoff_snapshot(directory)
        if blocked and cutoff_pending and not markers:
            # A marker can become visible after the cutoff's clock sample.
            # Its existence closes authorization even before the clock resamples.
            blocked, markers, contended = marker_snapshot(directory)
            if markers or blocked and not contended:
                return True, False
    except (ValueError, OSError, TypeError, KeyError):
        return True, False
    if cutoff_pending and not markers:
        return False, True
    return blocked, False


@contextmanager
def hold_marker_observation(session, *, artifact_directory=None):
    """Yield the locked marker directory and whether a writer prevented locking."""
    descriptor = None
    contended = False
    try:
        try:
            directory = _marker_control_path(artifact_directory, session=session)
            flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(directory / ".lock", flags)
            except FileNotFoundError:
                # First use must share the same lock as the first marker writer.
                directory.mkdir(parents=True, exist_ok=True, mode=0o700)
                descriptor = os.open(directory / ".lock", flags | os.O_CREAT, 0o600)
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Durability control lock is not a regular file")
            # The writer may already own this lock and need the policy lock.
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                directory = None
                contended = True
        except (ValueError, OSError, TypeError, KeyError):
            directory = None
        yield directory, contended
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                logging.getLogger(__name__).warning("Durability control lock release could not be confirmed")


@contextmanager
def guard_authorization_commit(session, *, artifact_directory=None):
    """Require a clear gate and resolved cutoff through the policy commit."""
    from round_robin.orchestration.budget import BudgetDenied, DurabilityCutoffPending

    with hold_marker_observation(session, artifact_directory=artifact_directory) as (directory, contended):
        if directory is None and not contended:
            raise BudgetDenied("durability_compromised")
        blocked, cutoff_pending = authorization_marker_state(artifact_directory, session=session)
        if blocked:
            raise BudgetDenied("durability_compromised")
        if cutoff_pending or directory is None:
            # A writer can release before the rescan. Without the lock this
            # transaction still cannot commit an ordered authorization.
            raise DurabilityCutoffPending("durability_compromised")
        yield


def _failure_anchor(data, markers, *, failed_at=None):
    from round_robin.orchestration.budget import aware
    timestamps = [] if failed_at is None else [failed_at]
    values = [item["timestamp"] for _, item in markers]
    if data.get("durability_compromised"):
        values.append(data.get("durability_failed_at"))
    for value in values:
        try:
            timestamps.append(aware(datetime.fromisoformat(value)))
        except (TypeError, ValueError, OverflowError):
            continue
    return min(timestamps, default=None)


def _record_failure(factory, code, *, directory, failed_at, marker_saved):
    try:
        with factory.begin() as session:
            policy, _ = lock_policies(session, "owner_operator")
            data = policy.metadata_json
            try:
                markers = _markers(directory)
            except (ValueError, OSError, TypeError, KeyError):
                markers = []
            anchor = _failure_anchor(data, markers, failed_at=failed_at)
            prior = data.get("durability_prior_dispatch_locked", False) if data.get("durability_compromised") else data.get("dispatch_locked", False)
            policy.spending_locked = True
            policy.metadata_json = {**data, "durability_compromised": True, "dispatch_locked": True, "durability_prior_dispatch_locked": prior, "durability_failure_code": code, "durability_failed_at": anchor.isoformat(), "backup_failure_unresolved": code == "backup_failed" or data.get("backup_failure_unresolved", False)}
            policy.version += 1
            from round_robin.orchestration.pauses import capture_durability_pauses
            # The failure anchor predates marker I/O and policy locking.
            # Validate active clocks against the current serialized observation.
            observed_at = utcnow()
            capture_durability_pauses(session, anchor, anchor=anchor, now=observed_at)
    except SQLAlchemyError:
        logging.getLogger(__name__).error("Durability failure could not be recorded; database writes and dispatch must remain closed")
        return marker_saved
    logging.getLogger(__name__).error("Durability compromised; writes and dispatch locked pending operator storage check")
    return True


def mark_failure(factory, code, *, artifact_directory: Path, control_directory: Path | None = None):
    if code not in {"artifact_storage_failed", "backup_failed"}:
        raise ValueError("Unsupported durability failure code")
    control_directory = control_directory or getattr(factory, "kw", {}).get("info", {}).get("durability_control_directory")
    directory = control_path(artifact_directory, control_directory)
    failed_at = None
    marker_saved = False
    entered = False
    not_recorded = object()
    recorded = not_recorded
    logger = logging.getLogger(__name__)
    with ExitStack() as publication:
        try:
            publication.enter_context(_marker_publication_lock(directory))
        except (OSError, ValueError):
            logger.warning("Durability marker timing could not be coordinated")
        else:
            # Make the pending writer observable before it can capture an
            # earlier timestamp. Capture it before waiting for the main lock.
            failed_at = utcnow()
        try:
            # Keep the marker and DB observation in the same ordering interval
            # as clear. A visible old marker cannot be cleared and recorded anew.
            with _marker_lock(directory):
                entered = True
                if failed_at is None:
                    # An unavailable phase lock must not prevent an independent
                    # marker. With only the main lock, sample inside its order.
                    failed_at = utcnow()
                try:
                    temporary = directory / (".pending_" + uuid4().hex)
                    final = directory / ("failure_" + uuid4().hex + ".json")
                    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    try:
                        with os.fdopen(descriptor, "wb") as stream:
                            stream.write(json.dumps({"code": code, "timestamp": failed_at.isoformat()}).encode())
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temporary, final)
                        _sync_directory(directory)
                        marker_saved = True
                    finally:
                        temporary.unlink(missing_ok=True)
                except (OSError, ValueError):
                    logger.critical("Independent durability marker unavailable; external operator quarantine is required if database recording also fails")
                if marker_saved:
                    publication.close()
                recorded = _record_failure(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)
        except (OSError, ValueError):
            logger.critical("Independent durability marker unavailable; external operator quarantine is required if database recording also fails")
        if entered:
            # Cleanup after a completed locked attempt cannot replay the old fault
            # outside its ordering interval, including after a concurrent clear.
            return marker_saved if recorded is not_recorded else recorded
        # Keep a sampled cutoff observable until the database-only fallback ends.
        return _record_failure(
            factory, code, directory=directory, failed_at=failed_at or utcnow(), marker_saved=marker_saved,
        )


def record_backup(factory, snapshot_hash):
    with factory.begin() as session:
        policy, _ = lock_policies(session, "owner_operator")
        policy.metadata_json = {**policy.metadata_json, "last_verified_backup_at": utcnow().isoformat(), "last_verified_backup_hash": snapshot_hash, "backup_failure_unresolved": False}


def storage_check(factory, artifact_directory: Path, *, clear=False, control_directory: Path | None = None):
    directory = control_path(artifact_directory, control_directory)
    result = None
    try:
        with preserve_storage_failure() as remember:
            # A diagnostic inspects stable markers without closing healthy readers.
            with _marker_lock(directory, exclusive=clear, protect_setup=True), remember():
                if clear:
                    _persist_marker_gate(factory, directory)
                result = _storage_check(factory, artifact_directory, clear=clear, directory=directory, remember=remember)
    except DurableStorageFailure:
        # The proof transaction and control lock must unwind before recording.
        mark_failure(factory, "artifact_storage_failed", artifact_directory=artifact_directory, control_directory=directory)
        raise
    except OSError:
        if result is None:
            raise
        logging.getLogger(__name__).warning("Storage check completed with an unconfirmed control lock release")
    return result


def _persist_marker_gate(factory, directory):
    """Persist a marker-only gate before proof can remove its last marker."""
    with factory.begin() as session:
        policy, _ = lock_policies(session, "owner_operator")
        data = policy.metadata_json
        markers = _markers(directory)
        if not markers or data.get("durability_compromised"):
            return
        anchor = _failure_anchor(data, markers)
        policy.spending_locked = True
        policy.metadata_json = {**data, "durability_compromised": True, "dispatch_locked": True,
            "durability_prior_dispatch_locked": data.get("dispatch_locked", False),
            "durability_failed_at": anchor.isoformat() if anchor is not None else None}
        policy.version += 1


def _restore_database_gate(factory, saved):
    """Restore the known gate if a clear commit succeeded without its ack."""
    try:
        with factory.begin() as session:
            policy, _ = lock_policies(session, "owner_operator")
            data = policy.metadata_json
            if data.get("durability_compromised") and data.get("dispatch_locked"):
                return True
            policy.spending_locked = True
            policy.metadata_json = {**data, "durability_compromised": True, "dispatch_locked": True,
                "durability_prior_dispatch_locked": bool(data.get("dispatch_locked") or saved.get("durability_prior_dispatch_locked", saved.get("dispatch_locked", False))),
                "durability_failed_at": saved["durability_failed_at"]}
            policy.version += 1
        return True
    except (SQLAlchemyError, OSError, ValueError):
        logging.getLogger(__name__).critical("Recovery gate restoration unavailable; independent operator quarantine may be required")
        return False


def _restore_removed_markers(directory, markers):
    """Restore original gate markers while the outer interval is still held."""
    logger = logging.getLogger(__name__)
    for path, data in markers:
        temporary = None
        descriptor = None
        try:
            if path.exists():
                continue
            temporary = directory / (".pending_restore_" + uuid4().hex)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            stream = os.fdopen(descriptor, "wb")
            descriptor = None
            with stream:
                stream.write(json.dumps(data).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except (OSError, ValueError):
            logger.critical("Durability marker restoration unavailable; independent operator quarantine may be required")
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    logger.critical("Durability marker descriptor cleanup unavailable")
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logger.critical("Durability marker temporary cleanup unavailable")
    try:
        _sync_directory(directory)
    except (OSError, ValueError):
        logger.critical("Durability marker restoration sync unavailable; independent operator quarantine may be required")


def _probe_artifact_storage(artifact_directory):
    store = ArtifactStore(artifact_directory)
    if shutil.disk_usage(store.directory).free < 64 * 1024 * 1024:
        raise ValueError("At least 64 MiB of free artifact storage is required")
    probe = store.directory / (".durability_probe_" + uuid4().hex)
    with preserve_storage_failure() as remember:
        with remember(), durable_storage_write():
            descriptor = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            stream = os.fdopen(descriptor, "wb")
            descriptor = None
            with remember(), durable_storage_write(), stream:
                with remember(), durable_storage_write():
                    stream.write(b"Round Robin private storage durability probe\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            with remember(), durable_storage_write():
                probe_directory_fd = os.open(store.directory, os.O_RDONLY)
            try:
                with remember(), durable_storage_write():
                    os.fsync(probe_directory_fd)
                    probe.unlink()
                    os.fsync(probe_directory_fd)
            finally:
                os.close(probe_directory_fd)
        finally:
            try:
                if descriptor is not None:
                    os.close(descriptor)
            finally:
                with remember(), durable_storage_write():
                    probe.unlink(missing_ok=True)
    return store


def _storage_check(factory, artifact_directory: Path, *, clear, directory, remember):
    """Probe durable storage under the same ordering as failure recording.

    Clearing never unlocks spending, restoration quarantine, a pre-existing
    dispatch lock or the drain setting. Paused execution resumes separately.
    """
    checked = 0
    removed = []
    saved_gate = None
    # Routine diagnostics only take the database policy lock after file proof.
    store = None if clear else _probe_artifact_storage(artifact_directory)
    try:
        with factory.begin() as session, remember():
            # For a clear this lock starts before file proof, even if the
            # failure was recorded only in the database.
            policy, _ = lock_policies(session, "owner_operator")
            markers = _markers(directory)
            data = policy.metadata_json
            checked_at = utcnow()
            if clear and (markers or data.get("durability_compromised")):
                # Proof bounds a new freeze to its observation. It does not
                # establish an earlier failure for an already frozen run.
                anchor = _failure_anchor(data, markers)
                cutoff = min(checked_at, anchor) if anchor is not None else checked_at
                saved_gate = {**data, "durability_failed_at": anchor.isoformat() if anchor is not None else None}
                from round_robin.orchestration.pauses import capture_durability_pauses
                capture_durability_pauses(session, cutoff, anchor=anchor, now=checked_at)
            if clear:
                store = _probe_artifact_storage(artifact_directory)
            from round_robin.database.visual_models import DesignSession, DesignVersion
            from round_robin.visual.service import owned_asset_bytes
            for artifact in session.scalars(select(ExportRecord).where(ExportRecord.status == "ready")):
                store.read(artifact.path, artifact.sha256)
                checked += 1
            for version in session.scalars(select(DesignVersion)):
                design = session.get(DesignSession, version.session_id)
                owned_asset_bytes(version, design, artifact_directory)
                for source, selector in (("svg_path", True), ("source_path", "source")):
                    if version.provenance.get(source):
                        owned_asset_bytes(version, design, artifact_directory, native_source=selector)
                checked += 1
            if markers:
                policy.spending_locked = True
            if clear:
                if data.get("restore_quarantine"):
                    raise ValueError("Storage checks cannot clear restoration quarantine")
                backup_failures = [item["timestamp"] for _, item in markers if item["code"] == "backup_failed"]
                verified = data.get("last_verified_backup_at")
                if data.get("backup_failure_unresolved") or (backup_failures and (not verified or max(backup_failures) >= verified)):
                    raise ValueError("Create a new verified backup before clearing a backup failure")
                for path, marker in markers:
                    removed.append((path, marker))
                    path.unlink()
                if saved_gate is None:
                    _prove_directory_sync(directory)
                else:
                    # A failed proof restores the saved gate in the handler below.
                    _sync_directory(directory)
                policy.metadata_json = {**{key: value for key, value in data.items() if key != "durability_prior_dispatch_locked"}, "durability_compromised": False, "dispatch_locked": bool(data.get("durability_prior_dispatch_locked", data.get("dispatch_locked", False))), "storage_checked_at": checked_at.isoformat()}
                policy.version += 1
            else:
                policy.metadata_json = {**data, "storage_checked_at": checked_at.isoformat()}
    except BaseException:
        if saved_gate is not None:
            restored = _restore_database_gate(factory, saved_gate)
            if not restored and not markers:
                code = saved_gate.get("durability_failure_code", "artifact_storage_failed")
                path = directory / ("failure_" + uuid4().hex + ".json")
                # If the original failure time was unknown, anchor the new
                # marker to the failed gate restoration itself.
                timestamp = saved_gate["durability_failed_at"] or utcnow().isoformat()
                removed.append((path, {"code": code, "timestamp": timestamp}))
        if removed:
            _restore_removed_markers(directory, removed)
        raise
    return {"status": "storage_checked", "retained_artifacts_verified": checked, "durability_gate_cleared": clear, "spending_unlocked": False, "provider_requests": 0}
