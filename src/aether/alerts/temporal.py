"""Resolve structured times against the owner message and calendar."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo


def resolve_time(
    absolute: str, after_seconds: int | None, received_at: datetime, timezone: str
) -> datetime | None:
    if after_seconds is not None:
        if absolute or type(after_seconds) is not int or after_seconds <= 0:
            return None
        try:
            return received_at.astimezone(UTC) + timedelta(seconds=after_seconds)
        except OverflowError:
            return None
    if "T" not in absolute:
        return None
    try:
        value = datetime.fromisoformat(absolute)
        local = ZoneInfo(timezone)
        if value.tzinfo is not None:
            return value.astimezone(UTC)
        candidates = {
            instant
            for fold in (0, 1)
            if (instant := value.replace(tzinfo=local, fold=fold).astimezone(UTC))
            .astimezone(local)
            .replace(tzinfo=None)
            == value
        }
        return next(iter(candidates)) if len(candidates) == 1 else None
    except (ValueError, OverflowError, KeyError):
        return None
