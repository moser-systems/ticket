"""The database holds naive UTC; people see and enter times in the configured time zone."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from ticket.domain import Msg, ValidationFailed


def utcnow() -> datetime:
    # whole seconds, as DATETIME columns store them
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def aware_to_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValidationFailed(Msg("the time needs a UTC offset"))
    # keeps clear of datetime's limits, where converting to another zone overflows
    if not 2000 <= value.year < 2200:
        raise ValidationFailed(Msg("invalid date or time"))
    return value.astimezone(UTC).replace(tzinfo=None)


def local_to_utc(value: str, tz: str) -> datetime:
    """Value of a datetime-local input. A time skipped by DST moves forward by the gap."""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise ValidationFailed(Msg("invalid date or time")) from e
    return aware_to_utc(parsed.replace(tzinfo=ZoneInfo(tz)))


def utc_to_local(value: datetime, tz: str) -> datetime:
    return value.replace(tzinfo=UTC).astimezone(ZoneInfo(tz))
