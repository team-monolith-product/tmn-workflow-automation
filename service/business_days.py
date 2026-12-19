from collections.abc import Iterator
from datetime import date, timedelta
from itertools import islice

from service.holidays import get_public_holidays

_DAY = timedelta(days=1)


def _business_days(
    start: date, end: date | None, exclude_holidays: bool
) -> Iterator[date]:
    month = None
    holidays = frozenset()
    current = start
    while end is None or current < end:
        if current.weekday() < 5:
            if exclude_holidays and month != (current.year, current.month):
                month = current.year, current.month
                holidays = get_public_holidays(*month)
            if current not in holidays:
                yield current
        current += _DAY


def is_business_day(target_date: date, exclude_holidays: bool = True) -> bool:
    return target_date.weekday() < 5 and (
        not exclude_holidays
        or target_date not in get_public_holidays(target_date.year, target_date.month)
    )


def count_business_days(
    start_date: date, end_date: date, exclude_holidays: bool = True
) -> int:
    if start_date > end_date:
        return -count_business_days(end_date, start_date, exclude_holidays)
    return sum(1 for _ in _business_days(start_date, end_date, exclude_holidays))


def get_business_days_in_range(
    start_date: date, end_date: date, exclude_holidays: bool = True
) -> list[date]:
    return list(_business_days(start_date, end_date, exclude_holidays))


def get_nth_business_day_from(
    start_date: date, n: int, exclude_holidays: bool = True
) -> date:
    if n <= 0:
        return start_date
    days = _business_days(start_date + _DAY, None, exclude_holidays)
    return next(islice(days, n - 1, n))
