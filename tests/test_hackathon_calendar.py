from datetime import date
from unittest.mock import MagicMock, patch

from service import hackathon_calendar as svc
from service.hackathon_calendar import (
    CALENDAR_PROPERTIES,
    LEAD_PROPERTIES,
    parse_event,
    sync_leads_to_calendar,
)


def _build_page(
    names, extra, *, title, start, end, status, email, size, place, duration, page_id
):
    page = {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "properties": {
            "이름": {"type": "title", "title": [{"plain_text": title}]},
            names.date: {
                "type": "date",
                "date": {"start": start, "end": end} if start else None,
            },
            names.status: {
                "type": "select",
                "select": {"name": status} if status else None,
            },
            names.assignee: {
                "type": "people",
                "people": [{"id": "u1", "name": "세윤", "person": {"email": email}}],
            },
            names.size: {"type": "number", "number": size},
            names.duration: {
                "type": "rich_text",
                "rich_text": [{"plain_text": duration}] if duration else [],
            },
            names.place: {
                "type": "rich_text",
                "rich_text": [{"plain_text": place}] if place else [],
            },
        },
    }
    page["properties"].update(extra)
    return page


def make_lead_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    email="ksy@team-mono.com",
    size=40,
    place="서울 A대",
    duration="4시간",
    page_id="lead-1",
):
    return _build_page(
        LEAD_PROPERTIES,
        {},
        title=title,
        start=start,
        end=end,
        status=status,
        email=email,
        size=size,
        place=place,
        duration=duration,
        page_id=page_id,
    )


def make_calendar_page(
    title="A대 해커톤",
    start="2026-12-08",
    end=None,
    status="수주·계약",
    email="ksy@team-mono.com",
    size=40,
    place="서울 A대",
    duration="4시간",
    page_id="cal-1",
    kind="리드",
    source_id="lead-1",
    client="A대 해커톤",
):
    extra = {
        svc.CALENDAR_PROPERTIES.client: {
            "type": "rich_text",
            "rich_text": [{"plain_text": client}] if client else [],
        },
        svc.CALENDAR_KIND: {"type": "select", "select": {"name": kind}},
        svc.CALENDAR_SOURCE_ID: {
            "type": "rich_text",
            "rich_text": [{"plain_text": source_id}] if source_id else [],
        },
    }
    return _build_page(
        CALENDAR_PROPERTIES,
        extra,
        title=title,
        start=start,
        end=end,
        status=status,
        email=email,
        size=size,
        place=place,
        duration=duration,
        page_id=page_id,
    )


class TestParseEvent:
    def test_parses_single_day(self):
        e = parse_event(make_lead_page(), LEAD_PROPERTIES)
        assert e.title == "A대 해커톤"
        assert e.start == e.end == date(2026, 12, 8)
        assert e.size == 40
        assert e.place == "서울 A대"
        assert e.source_id == "lead-1"

    def test_parses_range(self):
        e = parse_event(make_lead_page(end="2026-12-09"), LEAD_PROPERTIES)
        assert e.end == date(2026, 12, 9)

    def test_datetime_is_converted_to_kst_date(self):
        e = parse_event(
            make_lead_page(start="2026-12-07T16:00:00.000+00:00"), LEAD_PROPERTIES
        )
        assert e.start == date(2026, 12, 8)

    def test_empty_date_still_parses(self):
        e = parse_event(make_lead_page(start=None), LEAD_PROPERTIES)
        assert e.date_raw is None and e.start is None

    def test_manual_row_without_source_id(self):
        page = make_calendar_page(kind="자체", source_id=None)
        e = parse_event(page, CALENDAR_PROPERTIES)
        assert e.kind == "자체"
        assert e.source_id is None


class TestSync:
    def run_sync(self, leads, calendar_rows, today=date(2026, 12, 3)):
        notion = MagicMock()
        responses = {"lead": leads, "calendar": calendar_rows}

        def query(**kwargs):
            key = "lead" if kwargs["data_source_id"] == "lead-ds" else "calendar"
            return {"results": responses[key], "has_more": False}

        notion.data_sources.query.side_effect = query
        with (
            patch.object(svc, "find_pipeline_data_source_id", return_value="lead-ds"),
            patch.object(svc, "ensure_calendar_data_source_id", return_value="cal-ds"),
        ):
            counts = sync_leads_to_calendar(notion, today)
        return notion, counts

    def test_creates_missing_lead(self):
        notion, counts = self.run_sync([make_lead_page()], [])
        assert counts == {"created": 1, "updated": 0, "unchanged": 0, "removed": 0}
        props = notion.pages.create.call_args.kwargs["properties"]
        assert props["출처 ID"]["rich_text"][0]["text"]["content"] == "lead-1"
        assert props["구분"]["select"]["name"] == "리드"
        assert props["일정"]["date"] == {"start": "2026-12-08", "end": None}

    def test_unchanged_lead_is_not_written(self):
        notion, counts = self.run_sync([make_lead_page()], [make_calendar_page()])
        assert counts == {"created": 0, "updated": 0, "unchanged": 1, "removed": 0}
        notion.pages.create.assert_not_called()
        notion.pages.update.assert_not_called()

    def test_changed_date_updates_row(self):
        notion, counts = self.run_sync(
            [make_lead_page(start="2026-12-10")], [make_calendar_page()]
        )
        assert counts["updated"] == 1
        assert notion.pages.update.call_args.kwargs["page_id"] == "cal-1"

    def test_lead_losing_its_date_is_trashed(self):
        notion, counts = self.run_sync(
            [make_lead_page(start=None)], [make_calendar_page()]
        )
        assert counts["removed"] == 1
        notion.pages.update.assert_called_once_with(page_id="cal-1", in_trash=True)

    def test_lost_or_on_hold_lead_is_trashed_not_mirrored(self):
        notion, counts = self.run_sync(
            [make_lead_page(status="무산")], [make_calendar_page()]
        )
        assert counts["removed"] == 1
        notion.pages.create.assert_not_called()

    def test_lost_lead_without_row_is_ignored(self):
        notion, counts = self.run_sync([make_lead_page(status="보류")], [])
        assert counts == {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
        notion.pages.create.assert_not_called()
        notion.pages.update.assert_not_called()

    def test_title_is_lead_card_title_as_is(self):
        notion, _ = self.run_sync([make_lead_page(title="부산내성중학교")], [])
        props = notion.pages.create.call_args.kwargs["properties"]
        assert props["행사 이름"]["title"][0]["text"]["content"] == "부산내성중학교"
        assert props["행사 업체"]["rich_text"][0]["text"]["content"] == "부산내성중학교"

    def test_never_writes_to_lead_database(self):
        calendar_rows = [
            make_calendar_page(page_id="cal-1", source_id="lead-1", start="2026-12-01"),
            make_calendar_page(page_id="cal-2", source_id="lead-2", client="B"),
        ]
        leads = [
            make_lead_page(page_id="lead-1"),
            make_lead_page(page_id="lead-2", status="무산"),
            make_lead_page(page_id="lead-3", title="C"),
        ]
        notion, _ = self.run_sync(leads, calendar_rows)
        for call in notion.pages.create.call_args_list:
            assert call.kwargs["parent"]["data_source_id"] == "cal-ds"
        written = {c.kwargs["page_id"] for c in notion.pages.update.call_args_list}
        assert written <= {"cal-1", "cal-2"}
        notion.databases.create.assert_not_called()
        notion.databases.update.assert_not_called()
        notion.data_sources.update.assert_not_called()

    def test_own_rows_are_never_touched(self):
        notion, _ = self.run_sync([make_lead_page()], [make_calendar_page()])
        for call in notion.pages.update.call_args_list:
            assert call.kwargs["page_id"] == "cal-1"
        calendar_filter = notion.data_sources.query.call_args_list[-1].kwargs["filter"]
        assert {"property": "구분", "select": {"equals": "리드"}} in calendar_filter[
            "and"
        ]

    def test_queries_only_events_from_a_week_before_today(self):
        notion, _ = self.run_sync([], [], today=date(2026, 12, 10))
        since = {"on_or_after": "2026-12-03"}
        lead_call, calendar_call = notion.data_sources.query.call_args_list
        assert lead_call.kwargs["filter"] == {
            "property": "🗓 행사일정(확정)",
            "date": since,
        }
        assert {"property": "일정", "date": since} in calendar_call.kwargs["filter"][
            "and"
        ]

    def test_event_that_already_ended_is_skipped_and_kept(self):
        past = make_lead_page(start="2026-12-01", end="2026-12-02")
        row = make_calendar_page(start="2026-12-01", end="2026-12-02")
        notion, counts = self.run_sync([past], [row], today=date(2026, 12, 3))
        assert counts == {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
        notion.pages.create.assert_not_called()
        notion.pages.update.assert_not_called()

    def test_multi_day_event_in_progress_is_still_synced(self):
        lead = make_lead_page(start="2026-12-02", end="2026-12-04")
        notion, counts = self.run_sync([lead], [], today=date(2026, 12, 3))
        assert counts["created"] == 1

    def test_row_whose_lead_is_gone_from_window_is_trashed(self):
        notion, counts = self.run_sync([], [make_calendar_page()])
        assert counts["removed"] == 1
        notion.pages.update.assert_called_once_with(page_id="cal-1", in_trash=True)


class TestFetchCalendarEvents:
    def fetch(self, rows, start, end):
        notion = MagicMock()
        notion.data_sources.query.return_value = {"results": rows, "has_more": False}
        with patch.object(svc, "find_calendar_data_source_id", return_value="cal-ds"):
            events = svc.fetch_calendar_events(notion, start, end)
        return notion, events

    def test_bounds_query_on_both_sides(self):
        notion, _ = self.fetch([], date(2026, 12, 7), date(2026, 12, 13))
        assert notion.data_sources.query.call_args.kwargs["filter"] == {
            "and": [
                {"property": "일정", "date": {"on_or_after": "2026-11-30"}},
                {"property": "일정", "date": {"on_or_before": "2026-12-13"}},
            ]
        }

    def test_filters_out_excluded_statuses(self):
        rows = [make_calendar_page(), make_calendar_page(status="취소", page_id="c2")]
        _, events = self.fetch(rows, date(2026, 12, 7), date(2026, 12, 13))
        assert len(events) == 1

    def test_pages_are_streamed_across_cursors(self):
        notion = MagicMock()
        notion.data_sources.query.side_effect = [
            {"results": [make_calendar_page()], "has_more": True, "next_cursor": "n"},
            {"results": [make_calendar_page(page_id="c2")], "has_more": False},
        ]
        pages = list(svc._iter_pages(notion, "cal-ds"))
        assert len(pages) == 2
        assert notion.data_sources.query.call_args.kwargs["start_cursor"] == "n"
