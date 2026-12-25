from datetime import datetime
from unittest.mock import Mock

import pytest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from scripts.sync_vacation_status import (
    KST,
    get_vacation_ends,
    select_targets,
    set_vacation_statuses,
)

EMAIL = "a@test.com"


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
    ends = get_vacation_ends([event(kind, 21, 23)], {}, at(22, 9))
    assert ends == {EMAIL: at(24)}


@pytest.mark.parametrize("kind", ["외근-간주(종일)", "외근-간주(오후)", "휴일근로"])
def test_work_events_are_not_vacation(kind):
    assert get_vacation_ends([event(kind)], {}, at(21, 14)) == {}


def test_unconfirmed_vacation_is_ignored():
    assert get_vacation_ends([event(status="REQUESTED")], {}, at(21, 9)) == {}


def test_event_code_name_takes_precedence():
    coded = {**event("외근"), "wk_event": "CODE"}
    assert get_vacation_ends([coded], {"CODE": "연차"}, at(21, 9)) == {EMAIL: at(22)}


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (at(21, 12, 59), {}),
        (at(21, 13), {EMAIL: at(21, 17)}),
        (at(21, 17), {}),
    ],
)
def test_half_day_is_shown_only_during_its_hours(now, expected):
    half = event("반차(오후)", hours=("13:00:00", "17:00:00"))
    assert get_vacation_ends([half], {}, now) == expected


def test_longest_overlapping_vacation_wins():
    events = [event(last=22), event(last=21)]
    assert get_vacation_ends(events, {}, at(21, 9)) == {EMAIL: at(23)}


def test_existing_status_and_deactivated_users_are_left_alone():
    ends = {EMAIL: at(22), "b@test.com": at(22), "c@test.com": at(22)}
    free = member("A", status_text="", status_emoji="")
    users = {
        "A@test.com": free,
        "b@test.com": member("B", status_text="회의 중"),
        "c@test.com": {**member("C"), "deleted": True},
        "d@test.com": member("D"),
    }
    assert select_targets(users, ends) == [(free, at(22))]


def failure(code: str) -> SlackApiError:
    return SlackApiError(code, {"ok": False, "error": code})


def test_status_is_set_with_expiration_and_admin_refusal_is_skipped():
    client = Mock(spec_set=WebClient)
    client.users_profile_set.side_effect = [failure("cannot_update_admin_user"), None]
    set_vacation_statuses(client, [(member("A"), at(22)), (member("B"), at(22))])
    assert client.users_profile_set.call_args.kwargs == {
        "user": "B",
        "profile": {
            "status_text": "휴가",
            "status_emoji": ":palm_tree:",
            "status_expiration": int(at(22).timestamp()),
        },
    }


def test_other_failures_are_raised_after_trying_everyone():
    client = Mock(spec_set=WebClient)
    client.users_profile_set.side_effect = [failure("invalid_auth"), None]
    with pytest.raises(ExceptionGroup, match="휴가 상태 변경 실패"):
        set_vacation_statuses(client, [(member("A"), at(22)), (member("B"), at(22))])
    assert client.users_profile_set.call_count == 2
