"""Private immutable local artifact bytes with opaque server-selected keys."""

import hashlib
import os
import re
import stat
import uuid
from pathlib import Path
from round_robin.errors import RoundRobinError
from round_robin.storage_failures import (
    durable_storage_write,
    preserve_storage_failure,
    sync_storage_directory,
)


class StorageFailure(RoundRobinError):
    pass


class ArtifactStore:
    def __init__(self, directory: Path, *, create: bool = True):
        self.directory = Path(directory).resolve()
        if create:
            with durable_storage_write():
                self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, key: str) -> Path:
        if not re.fullmatch(r"[a-z]+_[a-f0-9]{32}\.bin", key):
            raise StorageFailure("Only server-issued artifact keys are supported")
        return self.directory / key

    def put(self, content: bytes, *, prefix="export") -> tuple[str, str]:
        with preserve_storage_failure() as remember:
            if not re.fullmatch(r"[a-z]+", prefix) or len(content) > 10 * 1024 * 1024:
                raise StorageFailure("Artifact is outside storage bounds")
            key = f"{prefix}_{uuid.uuid4().hex}.bin"
            path = self._path(key)
            temporary = self.directory / (key + ".pending")
            with remember(), durable_storage_write():
                descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            published = False

            def cleanup(operation, *args, **kwargs):
                try:
                    with remember(), durable_storage_write():
                        operation(*args, **kwargs)
                except BaseException:
                    pass

            try:
                # Classify the primary mutation before best-effort cleanup so that
                # an existing durability failure keeps priority over cleanup faults.
                with remember(), durable_storage_write():
                    stream = os.fdopen(descriptor, "wb")
                    descriptor = None  # The stream owns the descriptor after fdopen succeeds.
                    with stream:
                        with remember(), durable_storage_write():
                            stream.write(content)
                            stream.flush()
                            os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    published = True
                with remember():
                    sync_storage_directory(self.directory)
            except BaseException:
                # Attempt every cleanup once. A protected cleanup failure can prove
                # a storage fault even when the original error was only local.
                if descriptor is not None:
                    cleanup(os.close, descriptor)
                if published:
                    cleanup(path.unlink, missing_ok=True)
                cleanup(temporary.unlink, missing_ok=True)
                raise
            return key, hashlib.sha256(content).hexdigest()

    def read(self, key: str, expected_sha256: str) -> bytes:
        # Open nonblocking before inspecting the descriptor so a replaced FIFO
        # cannot hang a download or backup. Verify the same descriptor we read.
        descriptor = os.open(self._path(key), os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 10 * 1024 * 1024:
                raise StorageFailure("Saved artifact failed integrity or size verification")
            stream = os.fdopen(descriptor, "rb")
            descriptor = -1  # The stream now owns the descriptor.
            with stream:
                content = stream.read(10 * 1024 * 1024 + 1)
        finally:
            if descriptor != -1:
                os.close(descriptor)
        if len(content) > 10 * 1024 * 1024 or hashlib.sha256(content).hexdigest() != expected_sha256:
            raise StorageFailure("Saved artifact failed integrity or size verification")
        return content

    def purge(self, key: str) -> None:
        from round_robin.operations.artifact_lifecycle import artifact_lifecycle
        with preserve_storage_failure() as remember:
            with artifact_lifecycle(self.directory):
                with remember(), durable_storage_write():
                    self._path(key).unlink(missing_ok=True)
