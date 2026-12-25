from datetime import datetime
from unittest.mock import Mock

import pytest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from scripts.sync_workevent_status import (
    KST,
    WorkStatus,
    build_status,
    get_work_statuses,
    select_targets,
    set_statuses,
)

EMAIL = "a@test.com"


@pytest.fixture(autouse=True)
def weekday_only(monkeypatch):
    monkeypatch.setattr(
        "scripts.sync_workevent_status.is_business_day", lambda day: day.weekday() < 5
    )


def vacation(end: datetime) -> WorkStatus:
    return build_status(("휴가", ":palm_tree:"), end)


def field_work(end: datetime) -> WorkStatus:
    return build_status(("외근", ":car:"), end)


def at(day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


def event(kind="연차", first=21, last=21, status="APPROVED", hours=(None, None)):
    return {
        "wk_event": kind,
        "event_name": kind,
        "wk_start_date": f"2026-12-{first}",
        "wk_end_date": f"2026-12-{last}",
        "evt_start_time": hours[0],
        "evt_end_time": hours[1],
        "status": status,
        "email": "A@test.com",
    }


def member(user_id="A", **profile):
    return {"id": user_id, "real_name": user_id, "profile": profile}


@pytest.mark.parametrize("kind", ["연차", "대체휴가", "본인 결혼 휴가"])
def test_full_day_vacation_lasts_until_midnight_after_last_day(kind):
    statuses = get_work_statuses([event(kind, 21, 23)], {}, at(22, 9))
    assert statuses == {EMAIL: vacation(at(24))}


def test_field_work_is_shown_without_vacation_mark():
    hours = ("13:00:00", "17:00:00")
    full = event("외근-간주(종일)", 21, 22)
    half = event("외근-간주(오후)", hours=hours)
    assert get_work_statuses([full], {}, at(21, 9)) == {EMAIL: field_work(at(23))}
    assert get_work_statuses([half], {}, at(21, 9)) == {}
    assert get_work_statuses([half], {}, at(21, 14)) == {EMAIL: field_work(at(21, 17))}


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("연차", "휴가"),
        ("반차(오전)", "휴가"),
        ("반차(오후)", "휴가"),
        ("대체휴가", "휴가"),
        ("대체휴가(오전)", "휴가"),
        ("대체휴가(오후)", "휴가"),
        ("대체휴가(시간)", "휴가"),
        ("무급휴가", "휴가"),
        ("본인 결혼 휴가", "휴가"),
        ("본인 또는 배우자 조부모 사망휴가", "휴가"),
        ("병가", "휴가"),
        ("병가(오후)", "휴가"),
        ("건강검진(오전)", "휴가"),
        ("건강검진(오후)", "휴가"),
        ("[공가] 예비군 공가", "예비군"),
        ("[공가] 예비군 공가(오후)", "예비군"),
        ("[공가] 민방위 공가", "민방위"),
        ("외근-간주(종일)", "외근"),
        ("외근-간주(오전)", "외근"),
        ("외근-간주(오후)", "외근"),
        ("재택근무", "재택"),
        ("휴일근로", "휴일근로"),
        ("휴일근로(오전)", "휴일근로"),
        ("휴일근로(오후)", "휴일근로"),
        ("휴일근로(시간)", "휴일근로"),
    ],
)
def test_every_kind_in_use_is_shown(kind, text):
    now = at(21, 10)
    entry = event(kind, hours=("09:00:00", "11:00:00"))
    status = get_work_statuses([entry], {}, now)[EMAIL]
    until = "11:00" if kind.endswith(("(오전)", "(오후)", "(시간)")) else "12/21(월)"
    assert status.text == f"{until}까지 {text}"


def test_holiday_work_joins_only_consecutive_days():
    saturday, sunday = event("휴일근로", 26, 26), event("휴일근로", 27, 27)
    monday = event("휴일근로", 28, 28)
    joined = get_work_statuses([saturday, sunday], {}, at(26, 9))
    separate = get_work_statuses([saturday, monday], {}, at(26, 9))
    assert joined[EMAIL].text == "12/27(일)까지 휴일근로"
    assert separate[EMAIL].text == "12/26(토)까지 휴일근로"


def test_unregistered_kind_is_reported(capsys):
    assert get_work_statuses([event("새 근태")], {}, at(21, 9)) == {}
    assert "새 근태" in capsys.readouterr().out


def test_unconfirmed_vacation_is_ignored():
    assert get_work_statuses([event(status="REQUESTED")], {}, at(21, 9)) == {}


def test_event_code_name_takes_precedence():
    coded = {**event("외근"), "wk_event": "CODE"}
    assert get_work_statuses([coded], {"CODE": "연차"}, at(21, 9)) == {
        EMAIL: vacation(at(22))
    }


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (at(21, 12, 59), {}),
        (at(21, 13), {EMAIL: vacation(at(21, 17))}),
        (at(21, 17), {}),
    ],
)
def test_half_day_is_shown_only_during_its_hours(now, expected):
    half = event("반차(오후)", hours=("13:00:00", "17:00:00"))
    assert get_work_statuses([half], {}, now) == expected


def test_longest_overlapping_event_wins():
    events = [event(last=22), event(last=21)]
    assert get_work_statuses(events, {}, at(21, 9)) == {EMAIL: vacation(at(23))}


def test_existing_status_and_deactivated_users_are_left_alone():
    statuses = dict.fromkeys((EMAIL, "b@test.com", "c@test.com"), vacation(at(22)))
    free = member("A", status_text="", status_emoji="")
    users = {
        "A@test.com": free,
        "b@test.com": member("B", status_text="회의 중"),
        "c@test.com": {**member("C"), "deleted": True},
        "d@test.com": member("D"),
    }
    assert select_targets(users, statuses) == [(free, vacation(at(22)))]


def failure(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


def test_status_is_set_with_expiration_and_admin_refusal_is_skipped():
    client = Mock(spec_set=WebClient)
    client.users_profile_set.side_effect = [failure("cannot_update_admin_user"), None]
    set_statuses(
        client, [(member("A"), vacation(at(22))), (member("B"), field_work(at(22)))]
    )
    assert client.users_profile_set.call_args.kwargs == {
        "user": "B",
        "profile": {
            "status_text": "12/21(월)까지 외근",
            "status_emoji": ":car:",
            "status_expiration": int(at(22).timestamp()),
        },
    }


def test_other_failures_are_raised_after_trying_everyone():
    client = Mock(spec_set=WebClient)
    client.users_profile_set.side_effect = [failure("invalid_auth"), None]
    with pytest.raises(ExceptionGroup, match="근태 상태 변경 실패"):
        set_statuses(
            client, [(member("A"), vacation(at(22))), (member("B"), field_work(at(22)))]
        )
    assert client.users_profile_set.call_count == 2


def test_status_text_shows_when_the_event_ends():
    assert vacation(at(29)).text == "12/28(월)까지 휴가"
    assert vacation(at(21, 17)).text == "17:00까지 휴가"


@pytest.mark.parametrize(
    ("following", "last_day"),
    [
        (event("대체휴가", 25, 25), 25),
        (event("연차", 28, 29), 29),
        (event("연차", 29, 29), 24),
        (event("외근-간주(종일)", 25, 25), 24),
        (event("반차(오전)", 25, 25, hours=("09:00:00", "13:00:00")), 24),
    ],
)
def test_separately_requested_vacation_days_are_joined(following, last_day):
    events = [following, event("연차", 24, 24)]
    if last_day == 29:
        events.append(event("연차", 25, 25))
    statuses = get_work_statuses(events, {}, at(24, 9))
    assert statuses == {EMAIL: vacation(at(last_day + 1))}
