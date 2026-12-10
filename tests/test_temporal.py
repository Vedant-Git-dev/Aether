from datetime import UTC, datetime

import pytest

from aether.alerts.temporal import resolve_time


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ("2026-03-08T02:30:00", None),
        ("2026-11-01T01:30:00", None),
        ("2026-11-01T01:30:00-04:00", datetime(2026, 11, 1, 5, 30, tzinfo=UTC)),
        ("2026-11-01T01:30:00-05:00", datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
        ("2026-11-02T09:00:00", datetime(2026, 11, 2, 14, tzinfo=UTC)),
    ],
)
def test_time_requires_a_unique_local_instant(local, expected):
    assert (
        resolve_time(local, None, datetime(2026, 3, 1, tzinfo=UTC), "America/New_York") == expected
    )


def test_duration_is_based_on_message_time():
    received = datetime(2026, 12, 10, 4, 30, tzinfo=UTC)
    assert resolve_time("", 300, received, "Asia/Kolkata") == received.replace(minute=35)
    assert resolve_time("2026-12-10T10:05:00", 300, received, "Asia/Kolkata") is None
