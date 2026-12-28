import json
from datetime import datetime
from unittest.mock import Mock, call

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from scripts import sync_workevent_status as sync

NOW = datetime(2026, 12, 28, 10, tzinfo=sync.KST)
EMAIL = "a@example.com"
EVENT = {
    "wk_start_date": "2026-12-27",
    "wk_end_date": "2026-12-29",
    "evt_start_time": "09:00:00",
    "evt_end_time": "18:00:00",
    "wk_event": "WNS_OUT_FULL",
    "email": EMAIL.upper(),
    "status": "INFORMED",
}
OUT = {
    "status_text": "외근 중",
    "status_emoji": ":briefcase:",
    "status_expiration": int(NOW.replace(hour=18).timestamp()),
}


@pytest.mark.parametrize(
    "code",
    [
        "WNS_VACATION_ALTER_TIME",
        "WNS_SP_DEATH_PARENT",
        "WNS_HEALTH_HOSPITAL",
        "WNS_PUBLIC_RESERVE_AM",
    ],
)
def test_leave_hides_reason_and_takes_precedence_only_during_registered_time(code):
    leave = dict(
        EVENT,
        wk_event=code,
        status="APPROVED",
        evt_start_time="10:00:00",
        evt_end_time="12:30:00",
    )
    end = NOW.replace(hour=12, minute=30)
    for events in ([EVENT, leave], [leave, EVENT]):
        assert sync.active_statuses(events, NOW.replace(hour=9)) == {EMAIL: OUT}
        assert sync.active_statuses(events, NOW) == {
            EMAIL: {
                "status_text": "휴가 중",
                "status_emoji": ":palm_tree:",
                "status_expiration": int(end.timestamp()),
            }
        }
        assert sync.active_statuses(events, end) == {EMAIL: OUT}


def test_skips_unconfirmed_out_of_range_and_unrelated_events():
    events = [
        dict(EVENT, status="PENDING"),
        dict(EVENT, status="CANCELLED"),
        dict(EVENT, email=None),
        dict(EVENT, wk_start_date="2026-12-29"),
        dict(EVENT, wk_end_date="2026-12-27"),
        dict(EVENT, wk_event="WNS_HOME"),
        dict(EVENT, wk_event="WNS_WORK_WEEKEND_FULL"),
        dict(EVENT, wk_event="WNS_SP_ABSENCE_UNPAID"),
    ]
    assert sync.active_statuses(events, NOW) == {}
    assert sync.active_statuses([EVENT], NOW.replace(hour=18)) == {}


@pytest.fixture
def clients(monkeypatch):
    bot, writer, store = Mock(), Mock(), Mock()
    bot.users_list.return_value = [
        {"members": [{"id": "U1", "profile": {"email": EMAIL}}]}
    ]
    bot.users_info.return_value = {"user": {"profile": sync.EMPTY}}
    store.get.return_value = None
    monkeypatch.setattr(sync, "get_workevent", Mock(return_value={"results": [EVENT]}))
    return bot, writer, store


def test_write_once_then_clear_only_owned_status_on_cancellation(clients):
    bot, writer, store = clients
    sync.sync_statuses(*clients, NOW)
    sync.get_workevent.assert_called_once_with(type="day", date="2026-12-28")
    writer.users_profile_set.assert_called_once_with(user="U1", profile=OUT)
    store.set.assert_called_once_with(
        "workevent:status:U1", json.dumps(OUT), exat=OUT["status_expiration"]
    )
    store.get.return_value = json.dumps(OUT)
    bot.users_info.return_value = {"user": {"profile": OUT}}
    sync.sync_statuses(*clients, NOW)
    assert writer.users_profile_set.call_count == 1
    sync.get_workevent.return_value = {"results": []}
    sync.sync_statuses(*clients, NOW)
    assert writer.users_profile_set.call_args == call(user="U1", profile=sync.EMPTY)
    store.delete.assert_called_once_with("workevent:status:U1")


@pytest.mark.parametrize("saved", [None, json.dumps(OUT)])
def test_preserves_manual_status_including_changed_expiration(clients, saved):
    bot, writer, store = clients
    store.get.return_value = saved
    bot.users_info.return_value = {"user": {"profile": dict(OUT, status_expiration=0)}}
    if saved:
        sync.get_workevent.return_value = {"results": []}
    assert sync.sync_statuses(*clients, NOW)["preserved"] == 1
    writer.users_profile_set.assert_not_called()
    store.set.assert_not_called()
    store.delete.assert_not_called()


def test_rescheduled_event_updates_only_an_unchanged_owned_status(clients):
    bot, writer, store = clients
    store.get.return_value = json.dumps(OUT)
    bot.users_info.return_value = {"user": {"profile": OUT}}
    sync.get_workevent.return_value = {
        "results": [dict(EVENT, evt_end_time="13:00:00")]
    }
    sync.sync_statuses(*clients, NOW)
    end = int(NOW.replace(hour=13).timestamp())
    shortened = dict(OUT, status_expiration=end)
    writer.users_profile_set.assert_called_once_with(user="U1", profile=shortened)
    store.set.assert_called_once_with(
        "workevent:status:U1", json.dumps(shortened), exat=end
    )


def test_wantedspace_failure_cannot_clear_status_or_log_query_key(clients):
    bot, writer, store = clients
    store.get.return_value = json.dumps(OUT)
    sync.get_workevent.side_effect = sync.RequestException("timeout ?key=private")
    with pytest.raises(RuntimeError, match="근태 조회 실패") as exc:
        sync.sync_statuses(*clients, NOW)
    assert "private" not in str(exc.value)
    bot.users_list.assert_not_called()
    writer.users_profile_set.assert_not_called()
    store.delete.assert_not_called()


def test_dry_run_reports_without_writes(clients):
    bot, _, store = clients
    assert sync.sync_statuses(bot, None, store, NOW)["외근 중"] == 1
    bot.users_profile_set.assert_not_called()
    store.set.assert_not_called()
    store.delete.assert_not_called()


def test_permission_failure_does_not_block_other_users_or_claim_ownership(clients):
    bot, writer, store = clients
    bot.users_list.return_value.append(
        {
            "members": [
                {"id": "U2", "profile": {"email": "b@example.com"}},
                {"id": "U3", "profile": {"email": "c@example.com"}, "deleted": True},
            ]
        }
    )
    sync.get_workevent.return_value["results"].extend(
        [dict(EVENT, email="b@example.com"), dict(EVENT, email="c@example.com")]
    )
    response = Mock(spec=SlackResponse, status_code=200)
    response.__getitem__ = Mock(return_value="not_allowed")
    writer.users_profile_set.side_effect = [SlackApiError("denied", response), None]
    counts = sync.sync_statuses(*clients, NOW)
    assert counts == {"error:not_allowed": 1, "외근 중": 1, "unmatched": 1}
    store.set.assert_called_once_with(
        "workevent:status:U2", json.dumps(OUT), exat=OUT["status_expiration"]
    )


def test_missing_user_token_never_uses_bot_to_write(monkeypatch):
    monkeypatch.delenv("SLACK_ROBOT_PROFILE_USER_TOKEN", raising=False)
    monkeypatch.setattr(sync, "WebClient", Mock())
    sync.main()
    sync.WebClient.assert_not_called()
