from datetime import UTC, date, datetime

from app.common.time import fiscal_year, now_utc, to_ist_date, today_ist


def test_fiscal_year_start():
    assert fiscal_year(date(2026, 4, 1)) == "2026-27"


def test_fiscal_year_end():
    assert fiscal_year(date(2027, 3, 31)) == "2026-27"


def test_fiscal_year_previous():
    assert fiscal_year(date(2026, 3, 31)) == "2025-26"


def test_fiscal_year_century_rollover():
    assert fiscal_year(date(2099, 5, 1)) == "2099-00"


def test_to_ist_date_crosses_midnight():
    assert to_ist_date(datetime(2027, 3, 31, 18, 30, tzinfo=UTC)) == date(2027, 4, 1)


def test_now_utc_is_aware_utc():
    assert now_utc().utcoffset().total_seconds() == 0


def test_today_ist_is_date():
    assert isinstance(today_ist(), date)
