from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_ist_date(dt: datetime) -> date:
    """Business date in Asia/Kolkata. Naive datetimes are assumed to be UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST).date()


def today_ist() -> date:
    return to_ist_date(now_utc())


def fiscal_year(d: date) -> str:
    """Indian fiscal year (1 Apr - 31 Mar), labelled e.g. '2026-27'."""
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{(start + 1) % 100:02d}"
