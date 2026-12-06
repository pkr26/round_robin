"""The first terminal transition bounds retained finishing authorization."""

from datetime import UTC, datetime, timedelta

RETRY_RESERVE_WINDOW = timedelta(minutes=30)
_TERMINAL = frozenset({"completed", "completed_with_limitations", "failed", "cancelled"})


def _aware(value: datetime) -> datetime:
    # SQLite returns naive timestamps for timezone-aware database columns.
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)


def _first_terminal_anchor(run) -> datetime | None:
    if run.first_terminal_at is not None:
        return _aware(run.first_terminal_at)
    if run.status in _TERMINAL or (run.report_version or 0) > 0:
        # Legacy/directly seeded rows cannot receive fresh time on each read.
        return _aware(run.created_at)
    return None


def mark_first_terminal(run, *, now: datetime) -> None:
    """Call before a terminal transition; preserve prior or legacy authority."""
    if run.first_terminal_at is None:
        run.first_terminal_at = _first_terminal_anchor(run) or _aware(now)


def retry_reserve_deadline(run) -> datetime | None:
    """Return the immutable deadline without mutating the run."""
    anchor = _first_terminal_anchor(run)
    return anchor + RETRY_RESERVE_WINDOW if anchor is not None else None


def retry_reserve_expired(run, *, now: datetime) -> bool:
    deadline = retry_reserve_deadline(run)
    return deadline is not None and _aware(now) >= deadline
