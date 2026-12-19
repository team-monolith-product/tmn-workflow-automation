"""
휴가 계산 로직 테스트
주말 포함 외근신청 시 평일만 계산되는지 검증
"""

from datetime import datetime
from unittest.mock import Mock

import pytest
import requests

from api import wantedspace
from scripts import notify_worktime_left as report
from scripts.notify_worktime_left import (
    get_daily_vacation_map,
    get_monthly_vacation_breakdown,
)


def test_weekend_vacation_calculation():
    """주말 포함 휴가 신청 시 평일만 계산되는지 테스트"""
    # 2025년 1월 3일(금) ~ 6일(월) 2일 휴가 신청
    mock_workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-03",  # 금요일
                "wk_end_date": "2025-01-06",  # 월요일
                "wk_counted_days": 2.0,  # 2일 휴가
            }
        ]
    }

    # 1월 3일이 금요일인 2025년 1월 테스트
    daily_map = get_daily_vacation_map(2025, 1, mock_workevent["results"])
    result = get_monthly_vacation_breakdown(2025, 1, daily_map)

    # 금요일 1일 + 월요일 1일 = 2일만 계산되어야 함
    assert result["used_days"] == 2.0, "주말 포함 휴가에서 평일만 계산되어야 함"


def test_daily_vacation_map_weekend():
    """일별 휴가 맵에서 주말 제외 확인"""
    mock_workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-03",  # 금요일
                "wk_end_date": "2025-01-06",  # 월요일
                "wk_counted_days": 2.0,
            }
        ]
    }

    daily_map = get_daily_vacation_map(2025, 1, mock_workevent["results"])

    # 3일(금): 1.0, 4일(토): 0.0, 5일(일): 0.0, 6일(월): 1.0
    assert daily_map[3] == 1.0, "금요일은 1일 휴가"
    assert daily_map[4] == 0.0, "토요일은 휴가 없음"
    assert daily_map[5] == 0.0, "일요일은 휴가 없음"
    assert daily_map[6] == 1.0, "월요일은 1일 휴가"


def test_weekday_only_vacation():
    """평일만 휴가 신청 시 정상 동작 확인"""
    mock_workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-07",  # 화요일
                "wk_end_date": "2025-01-09",  # 목요일
                "wk_counted_days": 3.0,
            }
        ]
    }

    daily_map = get_daily_vacation_map(2025, 1, mock_workevent["results"])
    result = get_monthly_vacation_breakdown(2025, 1, daily_map)
    assert result["used_days"] == 3.0, "평일만 휴가 시 정상 계산"


def test_partial_vacation_with_weekend():
    """반차 포함 주말 휴가 테스트"""
    mock_workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-03",  # 금요일
                "wk_end_date": "2025-01-06",  # 월요일
                "wk_counted_days": 1.0,  # 1일 휴가 (반차 2개)
            }
        ]
    }

    daily_map = get_daily_vacation_map(2025, 1, mock_workevent["results"])

    # 1일 휴가를 2개 평일로 나누면 각각 0.5일
    assert daily_map[3] == 0.5, "금요일 반차"
    assert daily_map[4] == 0.0, "토요일 휴가 없음"
    assert daily_map[5] == 0.0, "일요일 휴가 없음"
    assert daily_map[6] == 0.5, "월요일 반차"


def test_weekend_only_vacation():
    """주말만 휴가 신청 시 (실제로는 발생하지 않지만 방어적 테스트)"""
    mock_workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-04",  # 토요일
                "wk_end_date": "2025-01-05",  # 일요일
                "wk_counted_days": 2.0,
            }
        ]
    }

    daily_map = get_daily_vacation_map(2025, 1, mock_workevent["results"])
    result = get_monthly_vacation_breakdown(2025, 1, daily_map)

    # 평일이 없으므로 휴가 적용 안됨
    assert result["used_days"] == 0.0, "주말만 신청 시 휴가 없음"
    assert daily_map[4] == 0.0, "토요일 휴가 없음"
    assert daily_map[5] == 0.0, "일요일 휴가 없음"


def test_overlapping_leave_across_months():
    workevent = {
        "results": [
            {
                "wk_start_date": "2025-01-31",
                "wk_end_date": "2025-02-04",
                "wk_counted_days": 1.5,
            },
            {
                "wk_start_date": "2025-02-03",
                "wk_end_date": "2025-02-03",
                "wk_counted_days": 1.0,
            },
        ]
    }

    daily_map = get_daily_vacation_map(2025, 2, workevent["results"])
    monthly = get_monthly_vacation_breakdown(2025, 2, daily_map)

    assert daily_map[3] == 1.0
    assert daily_map[4] == 0.5
    assert sum(monthly.values()) == 1.5


@pytest.fixture
def report_client(monkeypatch):
    client = Mock()
    client.users_list.return_value = [
        {
            "members": [
                {"id": "U1", "real_name": "Ari", "profile": {"email": "a@test.com"}}
            ]
        },
        {
            "members": [
                {"id": "U2", "real_name": "Bo", "profile": {"email": "b@test.com"}},
                {"id": "U3", "real_name": "Skip", "profile": None},
            ]
        },
    ]
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 1, tzinfo=report.KST)
    monkeypatch.setattr(report, "datetime", clock)
    monkeypatch.setattr(report, "WebClient", lambda token: client)
    monkeypatch.setattr(report, "get_public_holidays", lambda year, month: [])
    monkeypatch.setattr("sys.argv", ["notify_worktime_left.py"])
    return client


def test_report_batches_monthly_leave_by_email(report_client, monkeypatch):
    event = {
        "wk_start_date": "2026-12-01",
        "wk_end_date": "2026-12-01",
        "wk_counted_days": 1,
    }
    get_events = Mock(
        return_value={
            "results": [
                {**event, "email": None},
                {**event, "email": "b@test.com"},
                {**event, "email": "A@test.com", "wk_counted_days": 0.5},
            ]
        }
    )
    monkeypatch.setattr(report, "get_workevent", get_events)

    report.main()

    get_events.assert_called_once_with(date="2026-12-01", type="month")
    report_client.users_list.assert_called_once_with(limit=200)
    report_client.users_info.assert_not_called()
    text = report_client.chat_postMessage.call_args.kwargs["blocks"][0]["text"]["text"]
    assert [
        line.split()
        for line in text.splitlines()
        if line.startswith(("Ari", "Bo", "Skip"))
    ] == [
        ["Ari", "8.0h", "반차"],
        ["Bo", "8.0h", "휴가"],
    ]


def test_incomplete_month_is_not_posted(report_client, monkeypatch):
    first = Mock(status_code=200)
    first.json.return_value = {"results": [], "next": "?page=2"}
    get = Mock(side_effect=[first, Mock(status_code=503)])
    monkeypatch.setattr(wantedspace, "requests_get_with_retry", get)

    with pytest.raises(requests.HTTPError, match="503"):
        report.main()

    report_client.chat_postMessage.assert_not_called()
