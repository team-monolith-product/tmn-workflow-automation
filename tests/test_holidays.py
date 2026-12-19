from datetime import date

import pytest
from requests import Timeout

from service import holidays
from service.business_days import (
    count_business_days,
    get_business_days_in_range,
    get_nth_business_day_from,
    is_business_day,
)

pytestmark = pytest.mark.usefixtures("fresh_holiday_cache")


def test_calendar_reuses_months_and_respects_direction(monkeypatch):
    calls = []

    def fetch(year, month):
        calls.append((year, month))
        items = {
            4: {"locdate": 20250430, "isHoliday": "Y"},
            5: [
                {"locdate": 20250502, "isHoliday": "N"},
                {"locdate": 20250505, "isHoliday": "Y"},
            ],
        }
        return {"response": {"body": {"items": {"item": items[month]}}}}

    monkeypatch.setattr(holidays, "get_rest_de_info", fetch)
    start, end = date(2025, 4, 29), date(2025, 5, 6)
    assert get_business_days_in_range(start, end) == [start, date(2025, 5, 2)]
    assert count_business_days(end, start) == -2
    assert count_business_days(start, end, exclude_holidays=False) == 5
    assert get_nth_business_day_from(start, 2) == end
    assert not is_business_day(date(2025, 5, 1))
    assert calls == [(2025, 4), (2025, 5)]


def test_failed_month_is_retried_and_manual_corrections_still_apply(monkeypatch):
    def fetch(year, month):
        if year == 2026:
            raise Timeout
        return {"response": {"body": {"items": ""}}}

    monkeypatch.setattr(holidays, "get_rest_de_info", fetch)
    assert not is_business_day(date(2026, 8, 17))
    assert is_business_day(date(2027, 8, 17))
    holiday = {"locdate": 20260818, "isHoliday": "Y"}
    monkeypatch.setattr(
        holidays,
        "get_rest_de_info",
        lambda year, month: {"response": {"body": {"items": {"item": holiday}}}},
    )
    assert not is_business_day(date(2026, 8, 18))
