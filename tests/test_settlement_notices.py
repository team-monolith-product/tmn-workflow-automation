from datetime import date

import pytest

from scripts import (
    notify_budget_rate,
    notify_monthly_close,
    notify_weekly_settlement,
    notify_withholding_tax,
)
from service import budget_rate, kamakama, scheduled_notice, settlement_calendar

HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1)}


@pytest.fixture(autouse=True)
def fake_holidays(monkeypatch):
    def is_business_day(day):
        return day.weekday() < 5 and day not in HOLIDAYS

    monkeypatch.setattr(settlement_calendar, "is_business_day", is_business_day)


def test_weekly_send_day_is_friday_or_earlier_for_holiday():
    assert settlement_calendar.weekly_send_day(date(2026, 12, 14)) == date(2026, 12, 18)
    assert settlement_calendar.weekly_send_day(date(2026, 12, 21)) == date(2026, 12, 24)


def test_first_settlement_day_skips_day_pulled_into_previous_month():
    assert not settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 31))
    assert settlement_calendar.is_first_settlement_day_of_month(date(2027, 1, 8))
    assert settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 4))
    assert not settlement_calendar.is_first_settlement_day_of_month(date(2026, 12, 11))


def test_withholding_due_date_moves_to_next_business_day():
    assert settlement_calendar.withholding_due_date(2027, 1) == date(2027, 1, 11)


def test_last_business_day_and_close_deadline():
    assert settlement_calendar.last_business_day(2026, 12) == date(2026, 12, 31)
    assert settlement_calendar.monthly_close_deadline(2026, 12) == date(2027, 1, 5)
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


class FakeSlack:
    def __init__(self, fail_channels: set[str] | None = None):
        self.sent: list[tuple[str, str]] = []
        self.fail_channels = fail_channels or set()

    def chat_postMessage(self, channel: str, text: str):
        if channel in self.fail_channels:
            raise RuntimeError(f"slack down for {channel}")
        self.sent.append((channel, text))


@pytest.fixture
def claims(monkeypatch):
    claimed: set[tuple[str, str]] = set()

    def claim(notice, period):
        if (notice, period) in claimed:
            return False
        claimed.add((notice, period))
        return True

    monkeypatch.setattr(scheduled_notice, "claim", claim)
    monkeypatch.setattr(
        scheduled_notice, "release", lambda n, p: claimed.discard((n, p))
    )
    return claimed


@pytest.fixture
def slack(monkeypatch):
    fake = FakeSlack()
    monkeypatch.setattr(kamakama, "get_client", lambda: fake)
    monkeypatch.setenv("KAMAKAMA_DM_USER", "U_TEST")
    monkeypatch.setenv("KAMAKAMA_CLOSE_CHANNEL", "C_CLOSE")
    monkeypatch.delenv("KAMAKAMA_AUDIT_FOLDER_ID", raising=False)
    return fake


def test_hourly_retry_sends_each_notice_once_per_period(claims, slack):
    for _ in range(2):
        notify_weekly_settlement.main(today=date(2026, 12, 18))
        notify_withholding_tax.main(today=date(2027, 1, 11))
        notify_monthly_close.main(today=date(2026, 12, 31))

    assert [channel for channel, _ in slack.sent] == ["U_TEST", "U_TEST", "C_CLOSE"]
    assert claims == {
        ("weekly_settlement", "2026-W51"),
        ("withholding_tax", "2027-01"),
        ("monthly_close", "2026-12"),
    }


def test_dry_run_does_not_claim(claims, slack):
    notify_withholding_tax.main(dry_run=True, today=date(2027, 1, 11))
    notify_monthly_close.main(dry_run=True, today=date(2026, 12, 31))
    assert claims == set()
    assert slack.sent == []


def test_failed_send_releases_claim_and_next_run_retries(claims, slack):
    slack.fail_channels.add("C_CLOSE")
    with pytest.raises(RuntimeError, match="slack down"):
        notify_monthly_close.main(today=date(2026, 12, 31))
    assert claims == set()

    slack.fail_channels.clear()
    notify_monthly_close.main(today=date(2026, 12, 31))
    assert len(slack.sent) == 1


def test_monthly_close_message_names_role_not_person():
    text = notify_monthly_close.build_message(2026, 12)
    assert "정산 담당자 DM" in text


BUDGET_VALUES = [
    ["구분", "세목", "", "", "예산", "집행내역", "집행 예정 금액"],
    ["운영비", "회의비", "", "", "1,000,000", "200,000", "100,000"],
]
BUDGET_FORMULAS = [
    BUDGET_VALUES[0],
    ["", "", "", "", "", "=SUMIF('지출내역'!$C:$C,B2,'지출내역'!$F:$F)", ""],
]


@pytest.fixture
def budget_env(monkeypatch, slack):
    monkeypatch.setenv(
        "KAMAKAMA_BUDGET_SHEETS",
        '[{"name": "동행", "id": "s1", "tab": "t"},'
        ' {"name": "기업연계", "id": "s2", "tab": "t"},'
        ' {"name": "울산", "id": "s3", "tab": "t"}]',
    )
    monkeypatch.setenv("KAMAKAMA_CHANNELS", "동행=C1, 기업연계=C2 ,울산 = C3")
    broken: set[str] = set()

    def read_budget_tab(spreadsheet_id, tab):
        if spreadsheet_id in broken:
            raise RuntimeError(f"sheet {spreadsheet_id} unreadable")
        return BUDGET_VALUES, BUDGET_FORMULAS

    monkeypatch.setattr(notify_budget_rate, "read_budget_tab", read_budget_tab)
    return broken


def test_budget_failure_does_not_block_other_businesses(claims, slack, budget_env):
    budget_env.add("s2")
    with pytest.raises(RuntimeError, match="1개 사업 실패 — 기업연계") as raised:
        notify_budget_rate.main(today=date(2026, 12, 4))
    assert "s2 unreadable" in str(raised.value)
    assert [channel for channel, _ in slack.sent] == ["C1", "C3"]

    budget_env.clear()
    notify_budget_rate.main(today=date(2026, 12, 4))
    assert [channel for channel, _ in slack.sent] == ["C1", "C3", "C2"]


def test_budget_slack_failure_releases_only_that_business(claims, slack, budget_env):
    slack.fail_channels.add("C1")
    with pytest.raises(RuntimeError, match="동행"):
        notify_budget_rate.main(today=date(2026, 12, 4))
    assert claims == {
        ("budget_rate", "2026-12:기업연계"),
        ("budget_rate", "2026-12:울산"),
    }


def test_business_channels_strips_whitespace(monkeypatch):
    monkeypatch.setenv("KAMAKAMA_CHANNELS", " 동행=C1, 기업연계 = C2 ,")
    assert kamakama.business_channels() == {"동행": "C1", "기업연계": "C2"}


def test_budget_number_formats():
    assert budget_rate._num("1,000,000원") == 1_000_000
    assert budget_rate._num(" 1,000 원 ") == 1_000
    assert budget_rate._num("(100,000)") == -100_000
    assert budget_rate._num("-") == 0
    assert budget_rate._num("") == 0
    assert budget_rate._num("-2,500") == -2_500
    assert budget_rate._num("₩3,000") == 3_000
    with pytest.raises(ValueError, match="별도"):
        budget_rate._num("별도")


def test_budget_raises_on_junk_amount():
    values = [row[:] for row in BUDGET_VALUES]
    values[1][4] = "확인중"
    with pytest.raises(ValueError, match="확인중"):
        budget_rate.analyze_budget(values, BUDGET_FORMULAS)


def test_budget_headers_match_with_padding_and_spacing():
    values = [
        ["구분", "세목", "", "", " 예 산 ", "집행내역  ", "집행예정금액"],
        ["운영비", "회의비", "", "", "1,000,000", "200,000", "100,000"],
    ]
    items = budget_rate.analyze_budget(values, BUDGET_FORMULAS)
    assert [(i["label"], round(i["rate"], 2)) for i in items] == [("회의비", 0.3)]


def test_budget_tab_reads_whole_columns(monkeypatch):
    ranges_seen = []

    def batch(spreadsheet_id, ranges, **kwargs):
        ranges_seen.append(ranges)
        return {"valueRanges": [{"values": []}]}

    monkeypatch.setattr(notify_budget_rate, "get_spreadsheet_values_batch", batch)
    notify_budget_rate.read_budget_tab("sheet", "우리'탭")
    assert ranges_seen == [["'우리''탭'!A:Z"], ["'우리''탭'!A:Z"]]


def test_first_settlement_day_skips_whole_holiday_week(monkeypatch):
    holidays = HOLIDAYS | {date(2027, 2, d) for d in range(8, 13)}
    holidays |= {date(2027, 1, d) for d in range(4, 9)}
    monkeypatch.setattr(
        settlement_calendar,
        "is_business_day",
        lambda day: day.weekday() < 5 and day not in holidays,
    )
    assert settlement_calendar.is_first_settlement_day_of_month(date(2027, 2, 5))
    assert not settlement_calendar.is_first_settlement_day_of_month(date(2027, 2, 19))
    assert settlement_calendar.is_first_settlement_day_of_month(date(2027, 1, 15))


def test_audit_drive_query_has_no_name_filter(monkeypatch):
    queries = []

    def list_drive_files(query, account, fields):
        queries.append(query)
        return [{"name": "2026-12-11_감사_동행.md"}, {"name": "x_감사_y"}]

    monkeypatch.setattr(notify_weekly_settlement, "list_drive_files", list_drive_files)
    names = notify_weekly_settlement.fetch_audit_file_names("folder")
    assert queries == ["'folder' in parents and trashed=false"]
    assert notify_weekly_settlement.last_audits(names) == {"동행": date(2026, 12, 11)}
