"""
정산 알림 발송일 계산 (카마카마봇 정기 알림 공용)

하영님 PC 에서 돌던 알림 4종의 날짜 규칙을 옮겼다. PC 버전은 담당자 연차도
보고 알림을 당겼지만, 여기서는 주말·공휴일만 본다.
"""

from datetime import date, timedelta

from service.business_days import is_business_day

WEEKDAY = "월화수목금토일"


def weekly_send_day(today: date) -> date | None:
    """그 주 정산일. 금요일이 공휴일이면 그 주의 직전 영업일로 당긴다.

    Returns:
        date | None: 주 전체가 휴일이면 None
    """
    day = today + timedelta(days=4 - today.weekday())
    while not is_business_day(day):
        if day.weekday() == 0:
            return None
        day -= timedelta(days=1)
    return day


def is_first_settlement_day_of_month(today: date) -> bool:
    """오늘이 이번 달 첫 정산일인지.

    지난주 정산일(공휴일 당김 반영)이 다른 달이면 이번 주가 첫 정산일이다.
    1/1(금) 공휴일 → 12/31 처럼 정산일이 앞 달로 넘어가는 경우도 이 비교로 걸러진다.
    """
    if weekly_send_day(today) != today:
        return False
    previous = weekly_send_day(today - timedelta(days=7))
    return previous is None or previous.month != today.month


def withholding_due_date(year: int, month: int) -> date:
    """그 달 원천세 납부기한: 10일, 주말·공휴일이면 다음 영업일"""
    day = date(year, month, 10)
    while not is_business_day(day):
        day += timedelta(days=1)
    return day


def last_business_day(year: int, month: int) -> date:
    """그 달 마지막 영업일"""
    day = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def monthly_close_deadline(year: int, month: int, deadline_day: int = 5) -> date:
    """강사비·단기인력 서류 마감: 다음 달 deadline_day 일, 주말·공휴일이면 직전 영업일"""
    day = date(year + month // 12, month % 12 + 1, deadline_day)
    while not is_business_day(day):
        day -= timedelta(days=1)
    return day


def format_day(day: date) -> str:
    """12/18(금) 형식"""
    return f"{day.month}/{day.day}({WEEKDAY[day.weekday()]})"
