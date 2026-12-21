from datetime import date, timedelta

from service.business_days import is_business_day

WEEKDAY = "월화수목금토일"


def weekly_send_day(today: date) -> date | None:
    day = today + timedelta(days=4 - today.weekday())
    while not is_business_day(day):
        if day.weekday() == 0:
            return None
        day -= timedelta(days=1)
    return day


def is_first_settlement_day_of_month(today: date) -> bool:
    if weekly_send_day(today) != today:
        return False
    week = today - timedelta(days=7)
    previous = weekly_send_day(week)
    while previous is None:
        week -= timedelta(days=7)
        previous = weekly_send_day(week)
    return (previous.year, previous.month) != (today.year, today.month)


def withholding_due_date(year: int, month: int) -> date:
    day = date(year, month, 10)
    while not is_business_day(day):
        day += timedelta(days=1)
    return day


def last_business_day(year: int, month: int) -> date:
    day = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def monthly_close_deadline(year: int, month: int, deadline_day: int = 5) -> date:
    day = date(year + month // 12, month % 12 + 1, deadline_day)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def format_day(day: date) -> str:
    return f"{day.month}/{day.day}({WEEKDAY[day.weekday()]})"
