from datetime import date
from unittest.mock import patch

from scripts import notify_hackathon_schedule as mod
from service.hackathon_calendar import CALENDAR_PROPERTIES, is_active, parse_event
from tests.test_hackathon_calendar import make_calendar_page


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
        text = mod.format_weekly_plan([], date(2026, 12, 7), {})
        assert "다음 주에 예정된 해커톤이 없습니다" in text
        assert "12월 7일(월) ~ 12월 13일(일)" in text

    def test_weekly_mentions_assignee_when_matched(self):
        text = mod.format_weekly_plan(
            [event()], date(2026, 12, 7), {"ksy@team-mono.com": "U123"}
        )
        assert "<@U123>" in text
        assert "40명" in text
        assert "12월 8일(화)" in text

    def test_falls_back_to_name_when_no_slack_match(self):
        text = mod.format_tomorrow_reminder([event()], date(2026, 12, 8), {})
        assert "담당 세윤" in text

    def test_shows_all_six_fields(self):
        text = mod.format_weekly_plan(
            [event(client="A대학교", place="서울 A대", duration="10:00~14:00")],
            date(2026, 12, 7),
            {},
        )
        for expected in [
            "A대 해커톤",
            "🏢 A대학교",
            "📅 12월 8일(화)",
            "📍 서울 A대",
            "👥 40명",
            "⏰ 10:00~14:00",
        ]:
            assert expected in text

    def test_missing_values_show_undecided(self):
        text = mod.format_weekly_plan(
            [event(place=None, size=None, duration=None, client=None)],
            date(2026, 12, 7),
            {},
        )
        assert "🏢 미정" in text and "📍 미정" in text
        assert "👥 미정" in text and "⏰ 미정" in text

    def test_company_hidden_when_same_as_title(self):
        text = mod.format_weekly_plan(
            [event(title="부산내성중학교", client="부산내성중학교")],
            date(2026, 12, 7),
            {},
        )
        assert "🏢" not in text

    def test_own_hackathon_is_tagged(self):
        text = mod.format_weekly_plan([event(kind="자체")], date(2026, 12, 7), {})
        assert "`자체`" in text
        assert "`자체`" not in mod.format_weekly_plan([event()], date(2026, 12, 7), {})


class TestRun:
    def run_mode(self, mode, today, events):
        with (
            patch.object(mod, "new_notion_client"),
            patch.object(mod, "fetch_calendar_events", return_value=events),
            patch.object(mod, "get_email_to_user_id", return_value={}),
            patch.object(mod, "WebClient") as slack,
            patch.dict("os.environ", {"SLACK_BOT_TOKEN": "x"}),
        ):
            mod._run(mode, today, dry_run=False)
            return slack.return_value.chat_postMessage

    def test_tomorrow_skips_when_no_event(self):
        post = self.run_mode("tomorrow", date(2026, 12, 7), [event(start="2026-12-20")])
        post.assert_not_called()

    def test_tomorrow_posts_event_starting_tomorrow(self):
        post = self.run_mode("tomorrow", date(2026, 12, 7), [event(start="2026-12-08")])
        post.assert_called_once()
        assert "내일" in post.call_args.kwargs["text"]
        assert post.call_args.kwargs["channel"] == "C0CNSN4QBAQ"

    def test_weekly_posts_next_week_on_friday(self):
        post = self.run_mode("weekly", date(2026, 12, 4), [event(start="2026-12-08")])
        text = post.call_args.kwargs["text"]
        assert "다음 주" in text
        assert "12월 7일(월)" in text

    def test_weekly_always_posts(self):
        post = self.run_mode("weekly", date(2026, 12, 4), [])
        post.assert_called_once()


class TestActive:
    def test_excluded_statuses_and_empty_date(self):
        assert is_active(event())
        assert not is_active(event(status="무산"))
        assert not is_active(event(status="취소"))
        assert not is_active(event(start=None))
