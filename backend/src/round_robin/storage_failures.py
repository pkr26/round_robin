"""Distinguish protected storage mutations from unrelated I/O failures."""

from contextlib import contextmanager
import errno
import os

from .errors import RoundRobinError


class DurableStorageFailure(OSError, RoundRobinError):
    """A private storage mutation could not establish its durability."""


@contextmanager
def preserve_storage_failure():
    """Remember classified faults before cleanup can replace their exception.

    The yielded context only records an already classified failure. Callers
    keep mutation classification at its actual origin; reads and arbitrary
    caller work do not become protected writes by entering this boundary.
    Each invocation owns its state, including when nested or used in threads.
    """
    failure = None

    @contextmanager
    def remember():
        nonlocal failure
        try:
            yield
        except DurableStorageFailure as error:
            if failure is None:
                failure = error
            raise

    try:
        yield remember
    finally:
        if failure is not None:
            raise failure from None


@contextmanager
def durable_storage_write():
    """Classify only operations known to create, change or sync private bytes.

    Reads, renderers and resource exhaustion do not establish a storage fault.
    Keep paths and the original exception text out of the classified exception.
    """
    try:
        yield
    except DurableStorageFailure:
        raise
    except OSError as error:
        if error.errno in {errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM}:
            raise DurableStorageFailure(error.errno, "Private storage mutation could not be confirmed") from None
        raise


def sync_storage_directory(path):
    """Prove directory writes and keep cleanup local after a successful sync."""
    with preserve_storage_failure() as remember:
        with durable_storage_write():
            descriptor = os.open(path, os.O_RDONLY)
        try:
            with remember(), durable_storage_write():
                os.fsync(descriptor)
        except BaseException:
            # The proof did not complete. Keep the first classified failure,
            # including one reported during cleanup of a failed local sync.
            try:
                with remember(), durable_storage_write():
                    os.close(descriptor)
            except OSError:
                pass
            raise
        else:
            os.close(descriptor)
