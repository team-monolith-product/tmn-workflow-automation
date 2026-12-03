from datetime import date
from unittest.mock import patch

from hackathon_calendar_fixture import make_calendar_page

from scripts import notify_hackathon_schedule as mod
from service.hackathon_calendar import CALENDAR_PROPERTIES, is_active, parse_event


def event(**kwargs):
    return parse_event(make_calendar_page(**kwargs), CALENDAR_PROPERTIES)


class TestWindows:
    def setup_method(self):
        self.events = [
            event(title="월", start="2026-12-07"),
            event(title="범위", start="2026-12-06", end="2026-12-08"),
            event(title="다음주", start="2026-12-14"),
            event(title="지난주", start="2026-11-30"),
        ]

    def test_overlapping_week_includes_ranges_crossing_week_start(self):
        hits = mod.events_overlapping(
            self.events, date(2026, 12, 7), date(2026, 12, 13)
        )
        assert [e.title for e in hits] == ["범위", "월"]

    def test_starting_on_excludes_ongoing_ranges(self):
        hits = mod.events_starting_on(self.events, date(2026, 12, 7))
        assert [e.title for e in hits] == ["월"]


class TestNextWeekStart:
    def test_friday_points_to_next_monday(self):
        assert mod.next_week_start(date(2026, 12, 4)) == date(2026, 12, 7)

    def test_monday_points_to_following_monday(self):
        assert mod.next_week_start(date(2026, 12, 7)) == date(2026, 12, 14)

    def test_sunday_points_to_next_day(self):
        assert mod.next_week_start(date(2026, 12, 6)) == date(2026, 12, 7)


class TestFormat:
    def test_weekly_empty(self):
        text = mod.format_weekly_plan([], date(2026, 12, 7))
        assert "다음 주에 예정된 해커톤이 없습니다" in text
        assert "12월 7일(월) ~ 12월 13일(일)" in text

    def test_shows_name_client_size_and_time(self):
        text = mod.format_weekly_plan(
            [
                event(
                    title="A대 AI 해커톤",
                    client="A대학교",
                    size=40,
                    duration="10:00~14:00",
                )
            ],
            date(2026, 12, 7),
        )
        for expected in [
            "A대 AI 해커톤",
            "🏢 A대학교",
            "👥 40명",
            "12월 8일(화)",
            "10:00~14:00",
        ]:
            assert expected in text

    def test_only_those_fields_are_shown(self):
        text = mod.format_weekly_plan([event()], date(2026, 12, 7))
        for banned in ["담당", "진행상태", "수주·계약", "📍", "<@", "`자체`"]:
            assert banned not in text

    def test_missing_values_show_undecided(self):
        text = mod.format_weekly_plan(
            [event(size=None, duration=None)], date(2026, 12, 7)
        )
        assert "👥 미정" in text
        assert "12월 8일(화) 시간 미정" in text

    def test_name_falls_back_to_client_when_hackathon_name_is_empty(self):
        text = mod.format_weekly_plan(
            [event(title=None, client="B대학교", kind="자체")], date(2026, 12, 7)
        )
        assert "*<https://notion.so/cal-1|B대학교>*" in text
        assert "🏢" not in text

    def test_client_hidden_when_same_as_name(self):
        text = mod.format_weekly_plan(
            [event(title="부산내성중학교", client="부산내성중학교")], date(2026, 12, 7)
        )
        assert "🏢" not in text

    def test_tomorrow_header(self):
        text = mod.format_tomorrow_reminder([event()], date(2026, 12, 8))
        assert "내일(12월 8일(화))" in text


class TestWhen:
    def when(self, start, end=None, duration=None):
        return mod.fmt_when(event(start=start, end=end, duration=duration))

    def test_multi_day_with_times(self):
        text = self.when(
            "2026-12-02T10:00:00.000+09:00", "2026-12-03T17:00:00.000+09:00"
        )
        assert text == "12월 2일(수) 10:00 ~ 12월 3일(목) 17:00"

    def test_single_day_with_start_and_end_time(self):
        text = self.when(
            "2026-12-02T10:00:00.000+09:00", "2026-12-02T17:00:00.000+09:00"
        )
        assert text == "12월 2일(수) 10:00~17:00"

    def test_single_day_with_start_time_only(self):
        assert self.when("2026-12-02T10:00:00.000+09:00") == "12월 2일(수) 10:00"

    def test_times_are_converted_to_kst(self):
        text = self.when(
            "2026-12-02T01:00:00.000+00:00", "2026-12-02T08:00:00.000+00:00"
        )
        assert text == "12월 2일(수) 10:00~17:00"

    def test_naive_time_is_read_as_is(self):
        assert self.when("2026-12-02T10:00:00.000") == "12월 2일(수) 10:00"

    def test_times_win_over_the_text_note(self):
        text = self.when("2026-12-02T10:00:00.000+09:00", duration="1박2일")
        assert "1박2일" not in text

    def test_date_only_falls_back_to_text(self):
        assert self.when("2026-12-02", "2026-12-03", "1박2일") == (
            "12월 2일(수) ~ 12월 3일(목) 1박2일"
        )

    def test_date_only_without_text_is_undecided(self):
        assert self.when("2026-12-02") == "12월 2일(수) 시간 미정"

    def test_start_time_with_date_only_end(self):
        text = self.when("2026-12-02T10:00:00.000+09:00", "2026-12-03")
        assert text == "12월 2일(수) 10:00 ~ 12월 3일(목)"


class TestReviewFixes:
    def test_slack_control_characters_are_escaped(self):
        text = mod.format_weekly_plan(
            [event(title="AI > 코딩 & <해커톤>", client="A&B")], date(2026, 12, 7)
        )
        assert "AI &gt; 코딩 &amp; &lt;해커톤&gt;>*" in text
        assert "🏢 A&amp;B" in text

    def test_same_day_events_are_ordered_by_start_time(self):
        late = event(title="가", start="2026-12-07T14:00:00.000+09:00")
        early = event(title="나", start="2026-12-07T10:00:00.000+09:00")
        day = date(2026, 12, 7)
        assert [e.title for e in mod.events_starting_on([late, early], day)] == [
            "나",
            "가",
        ]
        hits = mod.events_overlapping([late, early], day, day)
        assert [e.title for e in hits] == ["나", "가"]

    def test_end_time_only_reads_as_an_end(self):
        e = event(start="2026-12-02", end="2026-12-02T17:00:00.000+09:00")
        assert mod.fmt_when(e) == "12월 2일(수) 17:00 종료"


class TestFilledTimesShowInSlack:
    def test_synced_note_time_reads_as_clock_times(self):
        e = event(
            start="2026-12-05T09:00:00.000+09:00",
            end="2026-12-05T17:00:00.000+09:00",
            duration="9~5시 하루",
        )
        text = mod.format_weekly_plan([e], date(2026, 12, 1))
        assert "12월 5일(토) 09:00~17:00" in text
        assert "하루" not in text


class TestRun:
    def run_mode(self, mode, today, events):
        order = []
        with (
            patch.object(mod, "new_notion_client"),
            patch.object(
                mod,
                "sync_leads_to_calendar",
                side_effect=lambda *a, **k: order.append("sync") or {},
            ) as sync,
            patch.object(
                mod,
                "fetch_calendar_events",
                side_effect=lambda *a, **k: order.append("fetch") or events,
            ) as fetch,
            patch.object(mod, "WebClient") as slack,
            patch.dict("os.environ", {"SLACK_BOT_TOKEN": "x"}),
        ):
            mod._run(mode, today)
            self.sync, self.order = sync, order
            return slack.return_value.chat_postMessage, fetch

    def test_sync_runs_once_right_before_reading_for_weekly(self):
        self.run_mode("weekly", date(2026, 12, 4), [])
        assert self.order == ["sync", "fetch"]
        assert self.sync.call_count == 1
        assert self.sync.call_args.args[1] == date(2026, 12, 4)

    def test_sync_runs_once_right_before_reading_for_tomorrow(self):
        self.run_mode("tomorrow", date(2026, 12, 7), [])
        assert self.order == ["sync", "fetch"]

    def test_tomorrow_skips_when_no_event(self):
        post, _ = self.run_mode(
            "tomorrow", date(2026, 12, 7), [event(start="2026-12-20")]
        )
        post.assert_not_called()

    def test_tomorrow_posts_event_starting_tomorrow(self):
        post, _ = self.run_mode(
            "tomorrow", date(2026, 12, 7), [event(start="2026-12-08")]
        )
        post.assert_called_once()
        assert "내일" in post.call_args.kwargs["text"]
        assert post.call_args.kwargs["channel"] == "C0CNSN4QBAQ"

    def test_weekly_posts_next_week_on_friday(self):
        post, _ = self.run_mode(
            "weekly", date(2026, 12, 4), [event(start="2026-12-08")]
        )
        text = post.call_args.kwargs["text"]
        assert "다음 주" in text
        assert "12월 7일(월)" in text

    def test_weekly_always_posts(self):
        post, _ = self.run_mode("weekly", date(2026, 12, 4), [])
        post.assert_called_once()

    def test_weekly_fetch_never_looks_before_the_run_date(self):
        _, fetch = self.run_mode("weekly", date(2026, 12, 4), [])
        _, window_start, window_end = fetch.call_args.args
        assert window_start == date(2026, 12, 7) > date(2026, 12, 4)
        assert window_end == date(2026, 12, 13)

    def test_tomorrow_fetch_is_only_tomorrow(self):
        _, fetch = self.run_mode("tomorrow", date(2026, 12, 7), [])
        _, window_start, window_end = fetch.call_args.args
        assert window_start == window_end == date(2026, 12, 8)

    def test_slack_users_are_not_listed(self):
        assert not hasattr(mod, "get_email_to_user_id")


class TestActive:
    def test_excluded_statuses_and_empty_date(self):
        assert is_active(event())
        assert not is_active(event(status="무산"))
        assert not is_active(event(status="취소"))
        assert not is_active(event(start=None))
