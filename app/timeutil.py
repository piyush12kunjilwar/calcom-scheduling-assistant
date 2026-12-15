"""Time zone helpers.

The model works in the user's local wall-clock time ("2026-12-17T14:00").
cal.com wants UTC ISO 8601 with a Z suffix. Everything that crosses that
boundary goes through this module so the conversion lives in one place.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def get_zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def parse_local(value: str, tz: ZoneInfo) -> datetime:
    """Parse an ISO datetime. Naive values are read as local time in `tz`."""
    text = value.strip().replace(" ", "T", 1)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def parse_api(value: str) -> datetime:
    """Parse a timestamp returned by cal.com (always has an offset or Z)."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_utc_z(dt: datetime) -> str:
    """Format as the UTC string cal.com expects, e.g. 2026-12-17T19:00:00.000Z."""
    utc = dt.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def parse_day(value: str) -> date:
    return date.fromisoformat(value.strip()[:10])


def day_bounds_utc(day_from: date, day_to: date, tz: ZoneInfo) -> tuple[str, str]:
    """UTC range covering local midnight of day_from to the end of day_to."""
    start = datetime.combine(day_from, time.min, tzinfo=tz)
    end = datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=tz)
    return to_utc_z(start), to_utc_z(end)


def human(dt: datetime, tz: ZoneInfo) -> str:
    """'Thu Dec 17, 2:00 PM' in the user's zone."""
    local = dt.astimezone(tz)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%a %b')} {local.day}, {hour}:{local.strftime('%M %p')}"


def human_time(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local.strftime('%M %p')}"


def local_iso(dt: datetime, tz: ZoneInfo) -> str:
    """Naive local ISO string (minute precision) the model can pass back verbatim."""
    return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M")


def now_context(tz: ZoneInfo, now: datetime | None = None) -> str:
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    return f"{now.strftime('%A, %B')} {now.day}, {now.year} {human_time(now, tz)} ({tz.key}); ISO {now.strftime('%Y-%m-%dT%H:%M')}"
