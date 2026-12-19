import json
from datetime import date
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from slack_sdk import WebClient

from scripts.notify_worktime_left import calculate_worktime, notify_worktime_left
from service.business_days import get_business_days_in_range


def vacation(start, end, days, email=None):
    return {
        "wk_start_date": start,
        "wk_end_date": end,
        "wk_counted_days": days,
        "email": email,
    }


def test_remaining_hours_exclude_weekends_and_account_for_worked_minutes():
    days = get_business_days_in_range(
        date(2025, 1, 1), date(2025, 2, 1), exclude_holidays=False
    )
    events = [
        vacation("2025-01-03", "2025-01-06", 1),
        vacation("2025-01-04", "2025-01-05", 2),
        vacation("2025-01-07", "2025-01-09", 3),
    ]
    hours, today, future = calculate_worktime(date(2025, 1, 6), days, 630, events)

    assert hours == pytest.approx((19 * 8 - 10.5) / 16.5)
    assert today == 0.5
    assert future == 3


def test_cross_month_leave_is_prorated_before_capping_overlaps():
    days = get_business_days_in_range(
        date(2025, 2, 1), date(2025, 3, 1), exclude_holidays=False
    )
    events = [
        vacation("2025-01-31", "2025-02-04", 1.5),
        vacation("2025-02-03", "2025-02-03", 1),
    ]
    assert calculate_worktime(date(2025, 2, 3), days, 0, events) == (8, 1, 0.5)


def response(status=200, **body):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    return result


@pytest.fixture
def slack(fresh_holiday_cache):
    client = Mock(spec_set=WebClient)
    client.users_list.return_value = [
        {
            "members": [
                {"id": "A", "real_name": "Ari", "profile": {"email": "a@test.com"}}
            ]
        },
        {
            "members": [
                {"id": "B", "real_name": "Bo", "profile": {"email": "b@test.com"}},
                {"id": "C", "real_name": "Skip", "profile": None},
            ]
        },
    ]
    return client


def test_report_uses_all_pages_and_batches_leave_by_email(slack, monkeypatch):
    monkeypatch.setenv("WANTEDSPACE_API_KEY", "original")
    pages = [
        response(response={"body": {"items": []}}),
        response(
            results=[{"email": "A@test.com", "wk_time": 240}],
            count=2,
            next="https://example.com/?page=2&key=other&date=other",
        ),
        response(results=[{"email": "b@test.com", "wk_time": 720}], count=2),
        response(
            results=[
                vacation("2026-12-02", "2026-12-02", 1, "b@test.com"),
                vacation("2026-12-02", "2026-12-02", 0.5, "A@test.com"),
            ]
        ),
    ]
    with patch("requests.Session.send", side_effect=pages) as send, patch("time.sleep"):
        notify_worktime_left(slack, date(2026, 12, 2))

    _, first, second, events = [
        urlsplit(call.args[0].url) for call in send.call_args_list
    ]
    assert second.hostname == first.hostname == "api.wantedspace.ai"
    assert second.path == first.path == "/tools/openapi/worktime/"
    assert parse_qs(second.query) == {
        "date": ["2026-12-01"],
        "page": ["2"],
        "key": ["original"],
    }
    assert events.path == "/tools/openapi/workevent/"
    assert parse_qs(events.query) == {
        "date": ["2026-12-01"],
        "type": ["month"],
        "key": ["original"],
    }
    slack.users_list.assert_called_once()
    slack.users_info.assert_not_called()
    slack.chat_postMessage.assert_called_once()
    text = slack.chat_postMessage.call_args.kwargs["blocks"][0]["text"]["text"]
    assert [
        line.split()
        for line in text.splitlines()
        if line.startswith(("Ari", "Bo", "Skip"))
    ] == [["Ari", "8.2h", "반차"], ["Bo", "7.8h", "휴가"]]


@pytest.mark.parametrize(
    ("last_page", "error"),
    [
        (response(503), requests.HTTPError),
        (response(results=[], next="?page=2"), ValueError),
        (response(results=[], count=1), ValueError),
    ],
)
def test_incomplete_month_is_not_posted(slack, last_page, error):
    pages = [
        response(response={"body": {"items": []}}),
        response(results=[], next="?page=2"),
        last_page,
    ]
    with patch("requests.Session.send", side_effect=pages), pytest.raises(error):
        notify_worktime_left(slack, date(2026, 12, 1))

    slack.chat_postMessage.assert_not_called()
