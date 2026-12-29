from datetime import datetime
from unittest.mock import MagicMock, Mock, call

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from scripts import sync_workevent_status as sync
from service import presence as presence_service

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
    "status_expiration": int(datetime(2026, 12, 29, tzinfo=sync.KST).timestamp()),
}
AWAY = {
    "status_text": "자리비움 중",
    "status_emoji": ":coffee:",
    "status_expiration": 0,
}
OFF = dict(AWAY, status_text="퇴근", status_emoji=":house:")
WORKING = dict(AWAY, status_text="근무 중", status_emoji=":large_green_circle:")
STOP = ":relaxed:*{}* *`자리비움중`* 입니다 (업무시작: `/wns in`)"
RESUME = (
    "*{}* `12월 28일(월)` *근무중* 입니다. (자리비움: `/wns stop`, 퇴근: `/wns out`)"
)
CLOCK_IN = "*{}* `12월 28일(월)` 출근했습니다."
CLOCK_OUT = "*{}* `12월 28일(월)` 퇴근했습니다."


def presence(template, name="홍길동"):
    return {
        "user": presence_service.WANTEDSPACE_BOT_USER_ID,
        "text": template.format(name),
    }


MIDNIGHT = datetime(2026, 12, 29, tzinfo=sync.KST)


@pytest.mark.parametrize(
    ("code", "text", "start", "end"),
    [
        ("WNS_VACATION_FULL", "휴가 중", NOW.replace(hour=0), MIDNIGHT),
        ("WNS_SP_DEATH_PARENT", "휴가 중", NOW.replace(hour=0), MIDNIGHT),
        ("WNS_HEALTH_HOSPITAL", "휴가 중", NOW.replace(hour=0), MIDNIGHT),
        ("WNS_VACATION_PM", "오후 휴가 중", NOW, MIDNIGHT),
        ("WNS_PUBLIC_RESERVE_AM", "오전 휴가 중", NOW, NOW.replace(hour=12)),
        ("WNS_VACATION_ALTER_TIME", "휴가 중", NOW, NOW.replace(hour=12)),
    ],
)
def test_leave_hides_reason_and_only_morning_or_hourly_leave_ends_before_midnight(
    code, text, start, end
):
    leave = dict(
        EVENT,
        wk_event=code,
        status="APPROVED",
        evt_start_time="10:00:00",
        evt_end_time="12:00:00",
    )
    expected = {
        "status_text": text,
        "status_emoji": ":palm_tree:",
        "status_expiration": int(end.timestamp()),
    }
    for hour in range(24):
        now = NOW.replace(hour=hour)
        status = expected if start <= now < end else OUT
        for events in ([EVENT, leave], [leave, EVENT]):
            assert sync.active_statuses(events, now) == {EMAIL: status}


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


@pytest.mark.parametrize("hour", [0, 8, 18, 23])
def test_field_work_lasts_all_day_regardless_of_registered_time(hour):
    assert sync.active_statuses([EVENT], NOW.replace(hour=hour)) == {EMAIL: OUT}


class Workspace:
    def __init__(self):
        self.events = [dict(EVENT)]
        self.profiles = {"U1": dict(sync.EMPTY, email=EMAIL)}
        self.records = {}
        self.presence = []
        self.worktimes = [{"username": "홍길동", "email": EMAIL.upper()}]
        self.bot = Mock(spec=sync.WebClient)
        self.bot.users_list.side_effect = lambda limit: [
            {"members": [{"id": user, "profile": profile}]}
            for user, profile in self.profiles.items()
        ]
        self.bot.users_info.side_effect = lambda user: {
            "user": {"profile": self.profiles[user]}
        }
        self.bot.conversations_history.side_effect = lambda **kwargs: [
            {
                "messages": [
                    dict(message, ts=str(-index))
                    for index, message in enumerate(self.presence)
                ]
            }
        ]
        self.writer = Mock(spec=sync.WebClient)
        self.writer.users_profile_set.side_effect = self.set_profile
        self.store = Mock(spec=sync.Redis)
        self.store.mget.side_effect = lambda keys: [self.records.get(k) for k in keys]
        self.store.set.side_effect = lambda key, value, exat: self.records.update(
            {key: value}
        )
        self.store.delete.side_effect = lambda key: self.records.pop(key, None)

    def set_profile(self, user, profile):
        self.profiles[user].update(profile)

    def run(self, *, dry_run=False, now=NOW):
        return sync.sync_statuses(
            self.bot, None if dry_run else self.writer, self.store, now
        )


@pytest.fixture
def ws(monkeypatch):
    workspace = Workspace()
    monkeypatch.setattr(
        sync, "get_workevent", Mock(return_value={"results": workspace.events})
    )
    monkeypatch.setattr(
        presence_service,
        "get_worktime",
        Mock(return_value={"results": workspace.worktimes}),
    )
    return workspace


def slack_error(code, status=200):
    return SlackApiError(
        code,
        SlackResponse(
            client=None,
            http_verb="POST",
            api_url="",
            req_args={},
            data={"ok": False, "error": code},
            headers={},
            status_code=status,
        ),
    )


def test_write_once_then_clear_only_owned_status_on_cancellation(ws):
    ws.run()
    sync.get_workevent.assert_called_once_with(type="day", date="2026-12-28")
    ws.writer.users_profile_set.assert_called_once_with(user="U1", profile=OUT)
    assert ws.store.set.call_args.kwargs["exat"] == OUT["status_expiration"]
    ws.run()
    assert ws.writer.users_profile_set.call_count == ws.bot.users_info.call_count == 1
    ws.events.clear()
    ws.run()
    assert ws.writer.users_profile_set.call_args == call(user="U1", profile=sync.EMPTY)
    assert not ws.records


def test_batches_idle_members_without_individual_requests(ws):
    ws.events.clear()
    ws.profiles.update({f"U{i}": {"email": f"{i}@example.com"} for i in range(2, 28)})
    ws.run()
    ws.store.mget.assert_called_once_with(
        [f"workevent:status:U{i}" for i in range(1, 28)]
    )
    ws.store.get.assert_not_called()
    ws.bot.users_info.assert_not_called()
    ws.profiles.clear()
    ws.run()
    assert ws.store.mget.call_count == 1


def test_never_claim_an_existing_identical_status(ws):
    ws.set_profile("U1", OUT)
    assert ws.run()["preserved"] == 1
    ws.bot.users_info.assert_not_called()
    ws.events.clear()
    ws.run()
    ws.writer.users_profile_set.assert_not_called()
    assert not ws.records


def test_rechecks_before_overwriting_a_new_manual_status(ws):
    ws.bot.users_info.side_effect = lambda user: {
        "user": {"profile": dict(sync.EMPTY, status_emoji=":memo:")}
    }
    assert ws.run()["preserved"] == 1
    ws.writer.users_profile_set.assert_not_called()
    assert not ws.records


def test_preserve_changed_expiration_then_resume_after_personal_status_expires(ws):
    ws.run()
    ws.set_profile("U1", dict(OUT, status_expiration=0))
    assert ws.run()["preserved"] == 1
    assert not ws.records
    ws.events.clear()
    ws.run()
    assert ws.profiles["U1"]["status_expiration"] == 0
    ws.events.append(EVENT)
    ws.set_profile("U1", sync.EMPTY)
    assert ws.run()["외근 중"] == 1


def test_resume_when_personal_status_expired_between_syncs(ws):
    ws.run()
    ws.set_profile("U1", sync.EMPTY)
    assert ws.run()["외근 중"] == 1
    assert ws.writer.users_profile_set.call_count == 2


def test_redis_failure_before_recording_prevents_untracked_write(ws):
    ws.store.set.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        ws.run()
    ws.writer.users_profile_set.assert_not_called()


@pytest.mark.parametrize("applied", [False, True])
def test_reschedule_with_lost_response_reconciles_either_status(ws, applied):
    ws.events[0]["wk_event"] = "WNS_VACATION_ALTER_TIME"
    ws.run()
    ws.events[0]["evt_end_time"] = "13:00:00"

    def timeout(user, profile):
        if applied:
            ws.set_profile(user, profile)
        raise TimeoutError

    ws.writer.users_profile_set.side_effect = timeout
    with pytest.raises(TimeoutError):
        ws.run()
    assert ws.store.set.call_args.kwargs["exat"] == int(
        NOW.replace(hour=18).timestamp()
    )
    ws.writer.users_profile_set.side_effect = ws.set_profile
    ws.run()
    assert ws.profiles["U1"]["status_expiration"] == int(
        NOW.replace(hour=13).timestamp()
    )
    assert ws.writer.users_profile_set.call_count == (2 if applied else 3)
    ws.events.clear()
    assert ws.run()["cleared"] == 1


def test_redis_outage_after_successful_slack_update_still_allows_cancellation(ws):
    ws.events[0]["wk_event"] = "WNS_VACATION_ALTER_TIME"
    ws.run()
    ws.events[0]["evt_end_time"] = "13:00:00"
    save = ws.store.set.side_effect

    def fail_commit(user, profile):
        ws.set_profile(user, profile)
        ws.store.set.side_effect = ConnectionError()

    ws.writer.users_profile_set.side_effect = fail_commit
    with pytest.raises(ConnectionError):
        ws.run()
    ws.store.set.side_effect = save
    ws.writer.users_profile_set.side_effect = ws.set_profile
    ws.events.clear()
    assert ws.run()["cleared"] == 1


def test_failed_deletion_does_not_block_new_event(ws):
    ws.run()
    ws.events.clear()
    ws.store.delete.side_effect = ConnectionError()
    with pytest.raises(ConnectionError):
        ws.run()
    ws.events.append(dict(EVENT, wk_event="WNS_VACATION_FULL"))
    assert ws.run()["휴가 중"] == 1


def test_ambiguous_slack_failure_can_be_cleared_after_cancellation(ws):
    def fail_after_write(user, profile):
        ws.set_profile(user, profile)
        raise slack_error("internal_error")

    ws.writer.users_profile_set.side_effect = fail_after_write
    with pytest.raises(SlackApiError, match="internal_error"):
        ws.run()
    ws.events.clear()
    ws.writer.users_profile_set.side_effect = ws.set_profile
    assert ws.run()["cleared"] == 1
    assert not ws.records


def test_wantedspace_failure_cannot_clear_status_or_log_query_key(ws):
    sync.get_workevent.side_effect = sync.RequestException("timeout ?key=private")
    with pytest.raises(RuntimeError, match="근태 조회 실패") as exc:
        ws.run()
    assert "private" not in str(exc.value)
    ws.bot.users_list.assert_not_called()
    ws.writer.users_profile_set.assert_not_called()
    ws.store.delete.assert_not_called()


def test_dry_run_reports_without_writes(ws):
    assert ws.run(dry_run=True)["외근 중"] == 1
    ws.writer.users_profile_set.assert_not_called()
    ws.store.set.assert_not_called()
    ws.store.delete.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    ["not_allowed", "cannot_update_admin_user", "user_not_found", "incomplete"],
)
def test_user_failure_does_not_block_other_users_or_claim_ownership(ws, failure):
    ws.profiles["U2"] = dict(sync.EMPTY, email="b@example.com")
    ws.events.extend(
        [dict(EVENT, email="b@example.com"), dict(EVENT, email="c@example.com")]
    )
    if failure == "incomplete":
        del ws.profiles["U1"]["status_expiration"]
    else:
        ws.writer.users_profile_set.side_effect = [slack_error(failure), None]
    counts = ws.run()
    assert counts["외근 중"] == counts["unmatched"] == 1
    assert list(ws.records) == ["workevent:status:U2"]


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("invalid_auth", 200),
        ("token_revoked", 200),
        ("missing_scope", 200),
        ("ratelimited", 429),
        ("not_admin", 200),
        ("unexpected", 200),
    ],
)
def test_global_failure_stops_job(ws, code, status):
    ws.writer.users_profile_set.side_effect = slack_error(code, status)
    with pytest.raises(SlackApiError, match=code):
        ws.run()
    assert not ws.records


def test_missing_user_token_never_uses_bot_to_write(monkeypatch):
    monkeypatch.delenv("SLACK_ROBOT_PROFILE_USER_TOKEN", raising=False)
    monkeypatch.setattr(sync, "WebClient", Mock())
    sync.main()
    sync.WebClient.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
def test_only_live_sync_uses_profile_token(monkeypatch, dry_run):
    monkeypatch.setenv("SLACK_ROBOT_PROFILE_USER_TOKEN", "profile")
    for key in ("SLACK_BOT_TOKEN", "REDIS_URL", "REDIS_PASSWORD"):
        monkeypatch.setenv(key, "local")
    monkeypatch.setattr(sync, "Redis", MagicMock())
    monkeypatch.setattr(sync, "sync_statuses", Mock(return_value={}))
    sync.main(dry_run=dry_run)
    bot, writer = sync.sync_statuses.call_args.args[:2]
    assert bot.token == "local"
    if dry_run:
        assert writer is None
    else:
        assert writer.token == "profile"


@pytest.mark.parametrize(
    ("template", "state", "month_day"),
    [
        (STOP, "자리비움중", None),
        (RESUME, "근무중", (12, 28)),
        (CLOCK_IN, "출근했습니다", (12, 28)),
        (CLOCK_OUT, "퇴근했습니다", (12, 28)),
    ],
)
def test_reads_presence_from_text_blocks_or_attachments(template, state, month_day):
    message = presence(template)
    text = message.pop("text")
    for content in (
        {"text": text},
        {"text": "", "blocks": [{"type": "section", "text": {"text": text}}]},
        {"attachments": [{"text": text}]},
        {"attachments": [{"fallback": text}]},
    ):
        assert presence_service.parse_presence(message | content) == (
            "홍길동",
            state,
            month_day,
        )


def test_ignores_requests_and_messages_from_other_users():
    assert presence_service.parse_presence(presence("*연차 신청*\n>신청인: {}")) is None
    assert presence_service.parse_presence(dict(presence(STOP), user="U1")) is None


@pytest.mark.parametrize("template", [RESUME, CLOCK_IN])
def test_away_until_latest_message_says_otherwise(ws, template):
    ws.events.clear()
    ws.presence[:] = [presence(STOP), presence(CLOCK_IN)]
    assert ws.run()["자리비움 중"] == 1
    ws.writer.users_profile_set.assert_called_once_with(user="U1", profile=AWAY)
    assert ws.bot.conversations_history.call_args.kwargs["oldest"] == str(
        datetime(2026, 12, 28, tzinfo=sync.KST).timestamp()
    )
    ws.run()
    assert ws.writer.users_profile_set.call_count == 1
    ws.presence.insert(0, presence(template))
    assert ws.run()["근무 중"] == 1
    assert ws.writer.users_profile_set.call_args == call(user="U1", profile=WORKING)


@pytest.mark.parametrize("template", [STOP, CLOCK_OUT, RESUME, CLOCK_IN])
def test_field_work_takes_precedence_over_presence(ws, template):
    ws.presence.append(presence(template))
    assert ws.run()["외근 중"] == 1
    ws.writer.users_profile_set.assert_called_once_with(user="U1", profile=OUT)


@pytest.mark.parametrize("template", [STOP, RESUME])
def test_leave_takes_precedence_over_presence(ws, template):
    ws.events[0]["wk_event"] = "WNS_VACATION_PM"
    ws.presence.append(presence(template))
    assert ws.run()["오후 휴가 중"] == 1


@pytest.mark.parametrize("template", [STOP, CLOCK_OUT, RESUME, CLOCK_IN])
def test_presence_has_no_end_time_and_clears_after_midnight(ws, template):
    ws.events.clear()
    ws.presence.append(presence(template))
    ws.run()
    assert ws.profiles["U1"]["status_expiration"] == 0
    assert ws.store.set.call_args.kwargs["exat"] is None
    ws.presence.clear()
    assert ws.run(now=datetime(2026, 12, 29, tzinfo=sync.KST))["cleared"] == 1
    assert not ws.records


@pytest.mark.parametrize("template", [STOP, CLOCK_IN])
def test_presence_preserves_personal_status(ws, template):
    ws.events.clear()
    ws.presence.append(presence(template))
    ws.set_profile("U1", {"status_emoji": ":memo:"})
    assert ws.run()["preserved"] == 1
    ws.writer.users_profile_set.assert_not_called()


@pytest.mark.parametrize(
    "worktimes", [[], [{"username": "홍길동", "email": "b@example.com"}]]
)
def test_never_guesses_between_same_names_or_unknown_names(ws, worktimes, capsys):
    ws.events.clear()
    ws.presence.append(presence(STOP))
    ws.worktimes[:] = worktimes and ws.worktimes + worktimes
    ws.run()
    assert "특정하지 못함: 1명" in capsys.readouterr().out
    ws.writer.users_profile_set.assert_not_called()


def test_worktime_is_not_requested_without_presence_messages(ws):
    ws.run()
    presence_service.get_worktime.assert_not_called()


def fail_history(ws):
    ws.bot.conversations_history.side_effect = slack_error("not_in_channel")


def fail_worktime(ws):
    presence_service.get_worktime.side_effect = sync.RequestException("?key=private")


def fail_worktime_count(ws):
    presence_service.get_worktime.side_effect = ValueError("?key=private")


@pytest.mark.parametrize("fail", [fail_history, fail_worktime, fail_worktime_count])
def test_presence_failure_only_holds_presence_statuses(ws, fail):
    ws.events.clear()
    ws.presence.append(presence(STOP))
    ws.run()
    ws.profiles["U2"] = dict(sync.EMPTY, email="b@example.com")
    ws.events.append(dict(EVENT, email="b@example.com"))
    fail(ws)
    with pytest.raises(RuntimeError, match="근무 상태 조회 실패") as exc:
        ws.run()
    assert "private" not in str(exc.value)
    assert ws.profiles["U1"]["status_text"] == "자리비움 중"
    assert ws.profiles["U2"]["status_text"] == "외근 중"
    ws.events.append(dict(EVENT, wk_event="WNS_VACATION_FULL"))
    with pytest.raises(RuntimeError):
        ws.run()
    assert ws.profiles["U1"]["status_text"] == "휴가 중"


def test_latest_message_wins_regardless_of_page_order(ws):
    ws.events.clear()
    old, new = dict(presence(STOP), ts="1"), dict(presence(RESUME), ts="2")
    for pages in ([old], [new]), ([new], [old]):
        ws.bot.conversations_history.side_effect = lambda pages=pages, **kwargs: [
            {"messages": page} for page in pages
        ]
        ws.run()
    ws.writer.users_profile_set.assert_called_once_with(user="U1", profile=WORKING)


def test_clock_out_replaces_away_until_clock_in(ws):
    ws.events.clear()
    ws.presence.append(presence(STOP))
    ws.run()
    ws.presence.insert(0, presence(CLOCK_OUT))
    assert ws.run()["퇴근"] == 1
    assert ws.writer.users_profile_set.call_args == call(user="U1", profile=OFF)
    ws.presence.insert(0, presence(CLOCK_IN))
    assert ws.run()["근무 중"] == 1


def test_leave_takes_precedence_over_clock_out(ws):
    ws.events[0]["wk_event"] = "WNS_VACATION_FULL"
    ws.presence.append(presence(CLOCK_OUT))
    assert ws.run()["휴가 중"] == 1


def test_late_clock_out_for_previous_day_is_not_shown_today(ws):
    ws.events.clear()
    ws.presence.append(presence(CLOCK_OUT.replace("28일(월)", "27일(일)")))
    ws.run()
    ws.writer.users_profile_set.assert_not_called()
