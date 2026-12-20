"""카마카마봇 정기 알림 4종의 날짜 규칙·본문 테스트 (외부 API 는 가짜로 바꾼다)"""

from datetime import date

import pytest

from scripts import notify_weekly_settlement, notify_withholding_tax
from service import budget_rate, settlement_calendar

# 2026-12-25(금) 성탄절, 2027-01-01(금) 신정
HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1)}


@pytest.fixture(autouse=True)
def fake_holidays(monkeypatch):
    def is_business_day(day):
        return day.weekday() < 5 and day not in HOLIDAYS

    monkeypatch.setattr(settlement_calendar, "is_business_day", is_business_day)


def test_weekly_send_day_is_friday_or_earlier_for_holiday():
    assert settlement_calendar.weekly_send_day(date(2026, 12, 14)) == date(2026, 12, 18)
    # 성탄절(금) → 목요일
    assert settlement_calendar.weekly_send_day(date(2026, 12, 21)) == date(2026, 12, 24)


def test_first_settlement_day_skips_day_pulled_into_previous_month():
    # 1/1(금) 신정 → 12/31(목) 정산일은 12월 것이므로 1월 첫 정산일은 1/8
    assert not settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 31))
    assert settlement_calendar.is_first_settlement_day_of_month(date(2027, 1, 8))
    assert settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 4))
    assert not settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 11))


def test_withholding_due_date_moves_to_next_business_day():
    # 2027-01-10 은 일요일 → 11일(월)
    assert settlement_calendar.withholding_due_date(2027, 1) == date(2027, 1, 11)


def test_last_business_day_and_close_deadline():
    assert settlement_calendar.last_business_day(2026, 12) == date(2026, 12, 31)
    # 2027-01-05(화) 는 영업일
    assert settlement_calendar.monthly_close_deadline(2026, 12) == date(2027, 1, 5)
    # 2026-12-05 는 토요일 → 4일(금)
    assert settlement_calendar.monthly_close_deadline(2026, 11) == date(2026, 12, 4)


def test_last_audits_picks_latest_per_business():
    names = [
        "2026-12-04_감사_동행.md",
        "2026-12-11_감사_동행_v2",
        "2026-12-10_전체감사_모두의AI챌린지.md",
        "메모.md",
    ]
    assert notify_weekly_settlement.last_audits(names) == {
        "동행": date(2026, 12, 11),
        "챌린지": date(2026, 12, 10),
    }


def test_weekly_message_marks_stale_and_missing():
    audits = {"동행": date(2026, 12, 4), "기업연계": date(2026, 12, 15)}
    text = notify_weekly_settlement.build_message(date(2026, 12, 18), audits)
    assert ":warning: 동행 — 마지막 감사 12/4 (14일 전)" in text
    assert ":white_check_mark: 기업연계" in text
    assert ":grey_question: 찾학컨 — 감사 기록 없음" in text


def test_withholding_main_sends_only_on_send_day(monkeypatch, capsys):
    notify_withholding_tax.main(dry_run=True, today=date(2027, 1, 8))
    assert "알림일 아님" in capsys.readouterr().out

    notify_withholding_tax.main(dry_run=True, today=date(2027, 1, 11))
    out = capsys.readouterr().out
    assert "12월분 원천세 납부기한 오늘입니다" in out


def test_budget_analysis_excludes_labor_and_totals():
    values = [
        ["구분", "세목", "", "", "예산", "집행내역", "집행 예정 금액"],
        ["운영비", "회의비", "", "", "1,000,000", "200,000", "100,000"],
        ["운영비", "인건비", "", "", "5,000,000", "0", "0"],
        ["운영비", "재료비", "", "", "1,000,000", "900,000", "0"],
        ["소계", "", "", "", "7,000,000", "1,100,000", "100,000"],
    ]
    formulas = [
        values[0],
        ["", "", "", "", "", "=SUMIF('지출내역'!$C:$C,B2,'지출내역'!$F:$F)", ""],
        ["", "", "", "", "", "=SUMIF('지출내역'!$C:$C,B3,'지출내역'!$F:$F)", ""],
        ["", "", "", "", "", "=SUMIF('지출내역'!$C:$C,B4,'지출내역'!$F:$F)", ""],
        ["", "", "", "", "", "=SUM(F2:F4)", ""],
    ]

    items = budget_rate.analyze_budget(values, formulas)

    assert [(i["label"], round(i["rate"], 2)) for i in items] == [
        ("회의비", 0.3),
        ("재료비", 0.9),
    ]
    text = budget_rate.build_budget_message(
        "동행", "sheet-id", items, date(2026, 12, 4)
    )
    assert "60% 이하 항목 *1건*" in text
    assert "• 회의비 — *30%* (100만 중 30만)" in text


def test_budget_message_none_when_all_items_above_threshold():
    items = [{"label": "재료비", "budget": 100.0, "used": 90.0, "rate": 0.9}]
    assert (
        budget_rate.build_budget_message("동행", "sheet-id", items, date(2026, 12, 4))
        is None
    )
