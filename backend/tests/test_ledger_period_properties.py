"""UTC period buckets conserve lifetime exposure without settling uncertainty."""

from datetime import datetime, time, timedelta, timezone
from decimal import Context, Decimal, localcontext

from hypothesis import given, settings, strategies as st
import pytest

from round_robin.database.models import BudgetOperation
from round_robin.orchestration.budget import operations_exposure


_OFFSETS = (-720, -480, 0, 330, 840)
_EXTRA_ROWS = st.lists(
    st.tuples(
        st.sampled_from(("settled", "unknown", "reserved", "held", "released")),
        st.integers(0, 75), st.integers(0, 1439), st.sampled_from(_OFFSETS),
        st.integers(0, 10_000), st.integers(0, 10_000), st.integers(0, 10_000),
    ),
    max_size=8,
)


def _operation(identity, state, when, reserved, observed, booking):
    return BudgetOperation(
        id=identity, status=state, authorized_at=when,
        reserved_usd=str(Decimal(reserved) / 1_000_000),
        settled_usd=None if observed is None else str(Decimal(observed) / 1_000_000),
        metadata_json={"conservative_booking_usd": str(Decimal(booking) / 1_000_000)},
    )


@pytest.mark.parametrize("period", ["daily", "monthly"])
@settings(max_examples=20, deadline=None, database=None, derandomize=True)
@given(positive_unknown=st.integers(1, 10_000), extras=_EXTRA_ROWS)
def test_period_partition_conserves_exposure_across_utc_boundaries(
    period, positive_unknown, extras,
):
    with localcontext(Context(prec=128)):
        origin = datetime(2026, 1, 1, tzinfo=timezone.utc)
        # Both following-month and previous-month local representations occur
        # in every example, while the authoritative instants remain UTC.
        specifications = [
            ("unknown", 30, 1425, 840, positive_unknown, None, 0),
            ("settled", 59, 15, -720, 700, 500, 0),
            ("reserved", 0, 15, -480, 900, None, 0),
            ("held", 74, 1425, 330, 400, None, 100),
            ("released", 35, 30, 0, 1000, 300, 500),
            *extras,
        ]
        original, canonical = [], []
        utc_dates = set()
        for index, (state, day, minute, offset, reserved, observed, booking) in enumerate(specifications):
            instant = origin + timedelta(days=day, minutes=minute)
            local = instant.astimezone(timezone(timedelta(minutes=offset)))
            original.append(_operation(
                f"offset_{index}", state, local, reserved, observed, booking,
            ))
            canonical.append(_operation(
                f"utc_{index}", state, instant, reserved, observed, booking,
            ))
            utc_dates.add(instant.date())

        if period == "daily":
            buckets = [datetime.combine(day, time(12), tzinfo=timezone.utc)
                       for day in sorted(utc_dates)]
        else:
            months = {(day.year, day.month) for day in utc_dates}
            buckets = [datetime(year, month, 15, 12, tzinfo=timezone.utc)
                       for year, month in sorted(months)]

        lifetime = operations_exposure(original)
        assert lifetime == operations_exposure(canonical)
        charges = []
        for bucket in buckets:
            actual = operations_exposure(original, now=bucket, period=period)
            # The same instant's timezone spelling cannot change its bill.
            assert actual == operations_exposure(canonical, now=bucket, period=period)
            charges.append(actual)
        assert sum(charges, Decimal("0")) == lifetime
