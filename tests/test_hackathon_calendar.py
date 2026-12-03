from datetime import date
from unittest.mock import MagicMock, patch

import pytest
from hackathon_calendar_fixture import make_calendar_page, make_lead_page, rich

from service import hackathon_calendar as svc
from service.hackathon_calendar import (
    CALENDAR_PROPERTIES,
    LEAD_PROPERTIES,
    parse_event,
    sync_leads_to_calendar,
)

TODAY = date(2026, 12, 3)


class TestParseEvent:
    def test_parses_single_day(self):
        e = parse_event(make_lead_page(), LEAD_PROPERTIES)
        assert e.title == e.client == "A대 해커톤"
        assert e.start == e.end == date(2026, 12, 8)
        assert e.size == 40
        assert e.duration == "4시간"
        assert e.source_id == "lead-1"

    def test_parses_range(self):
        e = parse_event(make_lead_page(end="2026-12-09"), LEAD_PROPERTIES)
        assert e.end == date(2026, 12, 9)

    def test_datetime_is_converted_to_kst_date(self):
        page = make_lead_page(start="2026-12-07T16:00:00.000+00:00")
        assert parse_event(page, LEAD_PROPERTIES).start == date(2026, 12, 8)

    def test_empty_date_still_parses(self):
        e = parse_event(make_lead_page(start=None), LEAD_PROPERTIES)
        assert e.date_raw is None and e.start is None

    def test_manual_row_without_source_id(self):
        page = make_calendar_page(kind="자체", source_id=None)
        e = parse_event(page, CALENDAR_PROPERTIES)
        assert e.kind == "자체" and e.source_id is None

    def test_display_name_falls_back_to_client(self):
        page = make_calendar_page(title=None, client="B대학교", kind="자체")
        e = parse_event(page, CALENDAR_PROPERTIES)
        assert e.title is None
        assert e.display_name == "B대학교"

    def test_display_name_prefers_hackathon_name(self):
        page = make_calendar_page(title="B대 AI 해커톤", client="B대학교")
        assert parse_event(page, CALENDAR_PROPERTIES).display_name == "B대 AI 해커톤"

    def test_empty_kind_is_treated_as_own(self):
        page = make_calendar_page()
        page["properties"]["구분"] = {"type": "select", "select": None}
        assert parse_event(page, CALENDAR_PROPERTIES).kind == "자체"

    def test_missing_kind_property_means_lead_row(self):
        assert parse_event(make_lead_page(), LEAD_PROPERTIES).kind == "리드"


class TestPropertyTypes:
    def test_plain_text_supports_common_types(self):
        assert svc._plain_text({"type": "multi_select", "multi_select": []}) is None
        multi = {
            "type": "multi_select",
            "multi_select": [{"name": "오전"}, {"name": "오후"}],
        }
        assert svc._plain_text(multi) == "오전, 오후"
        formula = {"type": "formula", "formula": {"type": "string", "string": "9~5시"}}
        assert svc._plain_text(formula) == "9~5시"
        empty = {"type": "formula", "formula": {"type": "number", "number": None}}
        assert svc._plain_text(empty) is None
        assert svc._plain_text({"type": "url", "url": "https://a.b"}) == "https://a.b"

    def test_unknown_type_still_fails_loudly(self):
        with pytest.raises(ValueError):
            svc._plain_text({"type": "people", "people": []})

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("40", 40),
            ("40명", 40),
            ("1,200명", 1200),
            ("40.0", 40),
            ("미정", None),
            (None, None),
        ],
    )
    def test_size_reads_first_number(self, text, expected):
        assert svc._parse_size(text) == expected

    def test_lead_with_text_size_and_multi_select_time_parses(self):
        page = make_lead_page()
        page["properties"]["규모(명)"] = rich("약 40명")
        page["properties"]["진행시간(본대회)"] = {
            "type": "multi_select",
            "multi_select": [{"name": "오전"}],
        }
        event = parse_event(page, LEAD_PROPERTIES)
        assert event.size == 40
        assert event.duration == "오전"


class TestTimes:
    def parsed(self, start, end=None):
        return parse_event(
            make_calendar_page(start=start, end=end), CALENDAR_PROPERTIES
        )

    def test_date_only_has_no_time(self):
        e = self.parsed("2026-12-02", "2026-12-03")
        assert e.start_time is None and e.end_time is None

    def test_start_and_end_times_are_kst(self):
        e = self.parsed(
            "2026-12-02T10:00:00.000+09:00", "2026-12-03T17:00:00.000+09:00"
        )
        assert (e.start_time.hour, e.start_time.minute) == (10, 0)
        assert (e.end_time.hour, e.end_time.minute) == (17, 0)
        assert (e.start, e.end) == (date(2026, 12, 2), date(2026, 12, 3))

    def test_utc_evening_rolls_into_next_kst_day(self):
        e = self.parsed("2026-12-02T16:00:00.000+00:00")
        assert e.start == date(2026, 12, 3)
        assert e.start_time.hour == 1

    def test_time_zone_is_kept_when_present(self):
        page = make_lead_page(start="2026-12-02T10:00:00.000", end=None)
        page["properties"]["🗓 행사일정(확정)"]["date"]["time_zone"] = "Asia/Seoul"
        e = parse_event(page, LEAD_PROPERTIES)
        assert e.date_raw["time_zone"] == "Asia/Seoul"
        props = svc.to_calendar_properties(e)
        assert props["일정"]["date"]["time_zone"] == "Asia/Seoul"

    def test_missing_time_zone_is_not_sent(self):
        e = self.parsed("2026-12-02T10:00:00.000+09:00")
        assert "time_zone" not in svc.to_calendar_properties(e)["일정"]["date"]


@pytest.mark.parametrize(
    "text,expected",
    [
        ("9~5시 하루", ("09:00", "17:00")),
        ("10:00~14:00", ("10:00", "14:00")),
        ("9:30 ~ 17:30", ("09:30", "17:30")),
        ("오전 10시~오후 5시", ("10:00", "17:00")),
        ("10시~14시", ("10:00", "14:00")),
        ("9시 30분~12시", ("09:30", "12:00")),
        ("10~2시", ("10:00", "14:00")),
        ("오후 1~5시", ("13:00", "17:00")),
        ("9~12시", ("09:00", "12:00")),
        ("1일(6H)", None),
        ("교육 6~8시간", None),
        ("총 9~10시간", None),
        ("10시~12시간", None),
        ("10시간~12시간", None),
        ("9~5시 간식 제공", ("09:00", "17:00")),
        ("1박 2일", None),
        ("6h", None),
        ("3~5시", None),
        ("18:00~09:00", None),
        ("1:30~5:00", None),
        ("1:00~3:00", None),
        ("오후 1:30~5:00", ("13:30", "17:00")),
        ("오후 1:00~오후 5:00", ("13:00", "17:00")),
        ("오전 5:00~9:00", ("05:00", "09:00")),
        ("10:00~2:00", ("10:00", "14:00")),
        ("09:00~17:00", ("09:00", "17:00")),
        ("25:00~26:00", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_time_range(text, expected):
    result = svc.parse_time_range(text)
    if expected is None:
        assert result is None
    else:
        assert (f"{result[0]:%H:%M}", f"{result[1]:%H:%M}") == expected


class TestTimeZone:
    def event(self, start, time_zone):
        page = make_lead_page(start=start)
        page["properties"]["🗓 행사일정(확정)"]["date"]["time_zone"] = time_zone
        return parse_event(page, LEAD_PROPERTIES)

    def test_naive_time_is_read_in_its_time_zone(self):
        e = self.event("2026-12-02T10:00:00.000", "America/New_York")
        assert e.start == date(2026, 12, 3)
        assert e.start_time.hour == 0

    def test_seoul_time_zone_stays(self):
        e = self.event("2026-12-02T10:00:00.000", "Asia/Seoul")
        assert (e.start, e.start_time.hour) == (date(2026, 12, 2), 10)

    def test_signature_matches_across_zone_notation(self):
        zoned = self.event("2026-12-02T10:00:00.000", "Asia/Seoul")
        offset = self.event("2026-12-02T10:00:00.000+09:00", None)
        assert zoned.signature() == offset.signature()


class SyncHarness:
    def run_sync(self, leads, calendar_rows, today=TODAY, past_rows=()):
        notion = MagicMock()

        def query(**kwargs):
            if kwargs["data_source_id"] == "lead-ds":
                return {"results": leads, "has_more": False}
            source_ids = [
                clause["rich_text"]["equals"]
                for clause in kwargs["filter"]["and"]
                if "rich_text" in clause
            ]
            if not source_ids:
                return {"results": calendar_rows, "has_more": False}
            matches = [
                row
                for row in [*calendar_rows, *past_rows]
                if row["properties"]["출처 ID"]["rich_text"]
                and row["properties"]["출처 ID"]["rich_text"][0]["plain_text"]
                == source_ids[0]
            ]
            return {"results": matches, "has_more": False}

        notion.data_sources.query.side_effect = query
        with (
            patch.object(svc, "find_pipeline_data_source_id", return_value="lead-ds"),
            patch.object(svc, "require_calendar_data_source_id", return_value="cal-ds"),
        ):
            counts = sync_leads_to_calendar(notion, today)
        return notion, counts


def source_lookups(notion):
    return [
        call.kwargs["filter"]
        for call in notion.data_sources.query.call_args_list
        if "출처 ID" in str(call.kwargs["filter"])
    ]


class TestSync(SyncHarness):
    def test_creates_missing_lead_with_only_the_four_fields(self):
        notion, counts = self.run_sync([make_lead_page()], [])
        assert counts == {"created": 1, "updated": 0, "unchanged": 0, "removed": 0}
        props = notion.pages.create.call_args.kwargs["properties"]
        assert set(props) == {
            "해커톤명",
            "기관명",
            "일정",
            "진행상태",
            "인원",
            "시간",
            "구분",
            "출처 ID",
            "리드 카드",
        }
        assert props["해커톤명"]["title"][0]["text"]["content"] == "A대 해커톤"
        assert props["기관명"]["rich_text"][0]["text"]["content"] == "A대 해커톤"
        assert props["인원"]["number"] == 40
        assert props["시간"]["rich_text"][0]["text"]["content"] == "4시간"
        assert props["일정"]["date"] == {"start": "2026-12-08", "end": None}
        assert props["구분"]["select"]["name"] == "리드"
        assert props["출처 ID"]["rich_text"][0]["text"]["content"] == "lead-1"

    def test_title_is_lead_card_title_as_is(self):
        notion, _ = self.run_sync([make_lead_page(title="부산내성중학교")], [])
        props = notion.pages.create.call_args.kwargs["properties"]
        assert props["해커톤명"]["title"][0]["text"]["content"] == "부산내성중학교"
        assert props["기관명"]["rich_text"][0]["text"]["content"] == "부산내성중학교"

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

    def test_event_that_already_ended_is_skipped_and_kept(self):
        past = make_lead_page(start="2026-12-01", end="2026-12-02")
        row = make_calendar_page(start="2026-12-01", end="2026-12-02")
        notion, counts = self.run_sync([past], [row])
        assert counts == {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
        notion.pages.create.assert_not_called()
        notion.pages.update.assert_not_called()

    def test_row_whose_lead_is_gone_from_window_is_trashed(self):
        notion, counts = self.run_sync([], [make_calendar_page()])
        assert counts["removed"] == 1
        notion.pages.update.assert_called_once_with(page_id="cal-1", in_trash=True)

    def test_lead_kind_row_without_source_id_is_never_trashed(self):
        orphan = make_calendar_page(page_id="mine", source_id=None, title="내 행사")
        notion, counts = self.run_sync([], [orphan])
        assert counts == {"created": 0, "updated": 0, "unchanged": 0, "removed": 0}
        notion.pages.update.assert_not_called()

    def test_never_writes_to_lead_database(self):
        rows = [
            make_calendar_page(page_id="cal-1", source_id="lead-1", start="2026-12-09"),
            make_calendar_page(page_id="cal-2", source_id="lead-2", client="B"),
        ]
        leads = [
            make_lead_page(page_id="lead-1"),
            make_lead_page(page_id="lead-2", status="무산"),
            make_lead_page(page_id="lead-3", title="C"),
        ]
        notion, _ = self.run_sync(leads, rows)
        for call in notion.pages.create.call_args_list:
            assert call.kwargs["parent"]["data_source_id"] == "cal-ds"
        written = {c.kwargs["page_id"] for c in notion.pages.update.call_args_list}
        assert written <= {"cal-1", "cal-2"}
        notion.databases.create.assert_not_called()
        notion.databases.update.assert_not_called()
        notion.data_sources.update.assert_not_called()


class TestSyncKeepsTimes(SyncHarness):
    def test_lead_times_are_copied_as_is(self):
        lead = make_lead_page(
            start="2026-12-09T10:00:00.000+09:00", end="2026-12-10T17:00:00.000+09:00"
        )
        notion, _ = self.run_sync([lead], [])
        date_prop = notion.pages.create.call_args.kwargs["properties"]["일정"]["date"]
        assert date_prop == {
            "start": "2026-12-09T10:00:00.000+09:00",
            "end": "2026-12-10T17:00:00.000+09:00",
        }

    def test_changed_time_on_same_day_updates_row(self):
        lead = make_lead_page(start="2026-12-09T14:00:00.000+09:00")
        row = make_calendar_page(start="2026-12-09T10:00:00.000+09:00")
        notion, counts = self.run_sync([lead], [row])
        assert counts["updated"] == 1

    def test_same_time_is_unchanged(self):
        lead = make_lead_page(start="2026-12-09T10:00:00.000+09:00")
        row = make_calendar_page(start="2026-12-09T10:00:00.000+09:00")
        _, counts = self.run_sync([lead], [row])
        assert counts["unchanged"] == 1


class TestFillTimesFromNote(SyncHarness):
    def created_date(self, **lead_kwargs):
        notion, _ = self.run_sync([make_lead_page(**lead_kwargs)], [])
        return notion.pages.create.call_args.kwargs["properties"]["일정"]["date"]

    def test_single_day_gets_times_from_note(self):
        date_prop = self.created_date(start="2026-12-05", duration="9~5시 하루")
        assert date_prop == {
            "start": "2026-12-05T09:00:00.000+09:00",
            "end": "2026-12-05T17:00:00.000+09:00",
        }

    def test_note_stays_in_the_time_column(self):
        notion, _ = self.run_sync(
            [make_lead_page(start="2026-12-05", duration="9~5시 하루")], []
        )
        props = notion.pages.create.call_args.kwargs["properties"]
        assert props["시간"]["rich_text"][0]["text"]["content"] == "9~5시 하루"

    def test_unreadable_note_leaves_date_only(self):
        date_prop = self.created_date(start="2026-12-05", duration="1일(6H)")
        assert date_prop == {"start": "2026-12-05", "end": None}

    def test_multi_day_event_is_not_guessed(self):
        date_prop = self.created_date(
            start="2026-12-05", end="2026-12-06", duration="9~5시 하루"
        )
        assert date_prop == {"start": "2026-12-05", "end": "2026-12-06"}

    def test_lead_that_already_has_times_is_left_alone(self):
        date_prop = self.created_date(
            start="2026-12-05T10:00:00.000+09:00", duration="9~5시 하루"
        )
        assert date_prop["start"] == "2026-12-05T10:00:00.000+09:00"
        assert date_prop["end"] is None

    def test_filled_row_is_stable_on_the_next_sync(self):
        lead = make_lead_page(start="2026-12-05", duration="9~5시 하루")
        row = make_calendar_page(
            start="2026-12-05T09:00:00.000+09:00",
            end="2026-12-05T17:00:00.000+09:00",
            duration="9~5시 하루",
        )
        notion, counts = self.run_sync([lead], [row])
        assert counts == {"created": 0, "updated": 0, "unchanged": 1, "removed": 0}
        notion.pages.update.assert_not_called()

    def test_row_without_times_is_updated_once_the_note_is_readable(self):
        lead = make_lead_page(start="2026-12-05", duration="9~5시 하루")
        row = make_calendar_page(start="2026-12-05", duration="9~5시 하루")
        _, counts = self.run_sync([lead], [row])
        assert counts["updated"] == 1

    def test_same_instant_in_another_offset_is_not_a_change(self):
        lead = make_lead_page(start="2026-12-05T00:00:00.000+00:00")
        row = make_calendar_page(start="2026-12-05T09:00:00.000+09:00")
        _, counts = self.run_sync([lead], [row])
        assert counts["unchanged"] == 1


class TestWrittenDatePayload(SyncHarness):
    def test_never_sends_offset_together_with_time_zone(self):
        notion, _ = self.run_sync(
            [make_lead_page(start="2026-12-05", duration="9~5시 하루")], []
        )
        date_prop = notion.pages.create.call_args.kwargs["properties"]["일정"]["date"]
        assert "+09:00" in date_prop["start"]
        assert "time_zone" not in date_prop

    def test_untitled_lead_is_not_rewritten_every_run(self):
        lead = make_lead_page(title=None)
        row = make_calendar_page(title="(이름 없음)", client=None)
        notion, counts = self.run_sync([lead], [row])
        assert counts["unchanged"] == 1
        notion.pages.update.assert_not_called()


def created(page, when):
    page["created_time"] = when
    return page


class TestDuplicatedRows(SyncHarness):
    def rows(self):
        original = created(
            make_calendar_page(page_id="orig"), "2026-12-01T00:00:00.000Z"
        )
        copy = created(
            make_calendar_page(page_id="copy", title="내가 복제한 행"),
            "2026-12-02T00:00:00.000Z",
        )
        return original, copy

    @pytest.mark.parametrize("reverse", [False, True])
    def test_only_the_oldest_row_is_synced(self, reverse):
        rows = list(self.rows())
        if reverse:
            rows.reverse()
        notion, counts = self.run_sync([make_lead_page()], rows)
        assert counts == {"created": 0, "updated": 0, "unchanged": 1, "removed": 0}
        notion.pages.update.assert_not_called()

    def test_copy_survives_when_the_lead_is_lost(self):
        notion, counts = self.run_sync(
            [make_lead_page(status="무산")], list(self.rows())
        )
        assert counts["removed"] == 1
        notion.pages.update.assert_called_once_with(page_id="orig", in_trash=True)


class TestFetchByKstDate:
    def fetch(self, rows):
        notion = MagicMock()
        notion.data_sources.query.return_value = {"results": rows, "has_more": False}
        with patch.object(svc, "require_calendar_data_source_id", return_value="cal"):
            return svc.fetch_calendar_events(
                notion, date(2026, 12, 5), date(2026, 12, 5)
            )

    def test_early_morning_event_is_kept_by_its_kst_date(self):
        events = self.fetch([make_calendar_page(start="2026-12-05T08:00:00.000+09:00")])
        assert [e.start for e in events] == [date(2026, 12, 5)]

    def test_neighbouring_days_are_dropped(self):
        rows = [
            make_calendar_page(start="2026-12-04", page_id="a"),
            make_calendar_page(start="2026-12-06", page_id="b"),
        ]
        assert self.fetch(rows) == []

    def test_identical_copy_is_listed_once(self):
        rows = [
            make_calendar_page(start="2026-12-05", page_id="a"),
            make_calendar_page(start="2026-12-05", page_id="b"),
        ]
        assert len(self.fetch(rows)) == 1

    def test_edited_copy_and_own_rows_are_all_listed(self):
        rows = [
            make_calendar_page(start="2026-12-05", page_id="a"),
            make_calendar_page(start="2026-12-05", page_id="b", title="2부"),
            make_calendar_page(
                start="2026-12-05", page_id="c", source_id=None, kind="자체"
            ),
            make_calendar_page(
                start="2026-12-05", page_id="d", source_id=None, kind="자체"
            ),
        ]
        assert len(self.fetch(rows)) == 4


class TestPostponedEvent(SyncHarness):
    def old_row(self, **kwargs):
        kwargs.setdefault("start", "2026-12-01")
        kwargs.setdefault("page_id", "old")
        return make_calendar_page(**kwargs)

    def test_postponed_event_updates_the_old_row_instead_of_adding(self):
        notion, counts = self.run_sync(
            [make_lead_page(start="2026-12-20")], [], past_rows=[self.old_row()]
        )
        assert counts == {"created": 0, "updated": 1, "unchanged": 0, "removed": 0}
        notion.pages.create.assert_not_called()
        update = notion.pages.update.call_args.kwargs
        assert update["page_id"] == "old"
        assert update["properties"]["일정"]["date"]["start"] == "2026-12-20"

    def test_oldest_row_is_reused_when_there_are_several(self):
        rows = [
            created(self.old_row(page_id="newer"), "2026-11-02T00:00:00.000Z"),
            created(self.old_row(page_id="first"), "2026-11-01T00:00:00.000Z"),
        ]
        notion, _ = self.run_sync(
            [make_lead_page(start="2026-12-20")], [], past_rows=rows
        )
        assert notion.pages.update.call_args.kwargs["page_id"] == "first"

    def test_lookup_asks_for_that_lead_only(self):
        notion, _ = self.run_sync([make_lead_page(page_id="lead-9")], [])
        assert source_lookups(notion) == [
            {
                "and": [
                    {"property": "구분", "select": {"equals": "리드"}},
                    {"property": "출처 ID", "rich_text": {"equals": "lead-9"}},
                ]
            }
        ]
        notion.pages.create.assert_called_once()

    def test_no_lookup_when_the_row_is_already_in_range(self):
        notion, _ = self.run_sync([make_lead_page()], [make_calendar_page()])
        assert source_lookups(notion) == []

    def test_no_lookup_for_lost_or_finished_leads(self):
        leads = [
            make_lead_page(status="무산", page_id="a"),
            make_lead_page(start="2026-12-01", end="2026-12-02", page_id="b"),
        ]
        notion, _ = self.run_sync(leads, [])
        assert source_lookups(notion) == []


class TestQueriesAreBoundedFromToday(SyncHarness):
    def test_sync_queries_only_from_today_inclusive(self):
        notion, _ = self.run_sync([], [], today=date(2026, 12, 10))
        on_or_after = {"on_or_after": "2026-12-10"}
        calls = {
            c.kwargs["data_source_id"]: c
            for c in notion.data_sources.query.call_args_list
        }
        assert calls["lead-ds"].kwargs["filter"] == {
            "property": "🗓 행사일정(확정)",
            "date": on_or_after,
        }
        calendar_filter = calls["cal-ds"].kwargs["filter"]["and"]
        assert {"property": "일정", "date": on_or_after} in calendar_filter
        assert {"property": "구분", "select": {"equals": "리드"}} in calendar_filter

    def test_only_source_lookups_have_no_date_bound(self):
        notion, _ = self.run_sync([make_lead_page(page_id="new")], [])
        for call in notion.data_sources.query.call_args_list:
            filter_text = str(call.kwargs["filter"])
            assert "on_or_after" in filter_text or "출처 ID" in filter_text

    def test_unfiltered_query_is_impossible(self):
        notion = MagicMock()
        with pytest.raises(TypeError):
            list(svc._iter_pages(notion, "ds"))
        notion.data_sources.query.assert_not_called()

    def test_pages_are_streamed_across_cursors(self):
        notion = MagicMock()
        notion.data_sources.query.side_effect = [
            {"results": [make_calendar_page()], "has_more": True, "next_cursor": "n"},
            {"results": [make_calendar_page(page_id="c2")], "has_more": False},
        ]
        pages = list(svc._iter_pages(notion, "cal-ds", filter={"x": 1}))
        assert len(pages) == 2
        assert notion.data_sources.query.call_args.kwargs["start_cursor"] == "n"


class TestFetchCalendarEvents:
    def fetch(self, rows, start, end):
        notion = MagicMock()
        notion.data_sources.query.return_value = {"results": rows, "has_more": False}
        with patch.object(
            svc, "require_calendar_data_source_id", return_value="cal-ds"
        ):
            events = svc.fetch_calendar_events(notion, start, end)
        return notion, events

    def test_bounds_query_one_day_wider_than_the_window(self):
        notion, _ = self.fetch([], date(2026, 12, 7), date(2026, 12, 13))
        assert notion.data_sources.query.call_args.kwargs["filter"] == {
            "and": [
                {"property": "일정", "date": {"on_or_after": "2026-12-06"}},
                {"property": "일정", "date": {"on_or_before": "2026-12-14"}},
            ]
        }

    def test_filters_out_excluded_statuses(self):
        rows = [make_calendar_page(), make_calendar_page(status="취소", page_id="c2")]
        _, events = self.fetch(rows, date(2026, 12, 7), date(2026, 12, 13))
        assert len(events) == 1


def block(kind, block_id="b", has_children=False, title=None):
    data = {"id": block_id, "type": kind, "has_children": has_children}
    if title is not None:
        data["child_database"] = {"title": title}
    return data


def children_response(blocks):
    return {"results": blocks, "has_more": False}


class TestDiscovery:
    def notion_with(self, tree):
        notion = MagicMock()
        notion.blocks.children.list.side_effect = lambda **kw: children_response(
            tree[kw["block_id"]]
        )
        notion.databases.retrieve.return_value = {"data_sources": [{"id": "lead-ds"}]}
        return notion

    def test_finds_top_level_database(self):
        tree = {
            svc.LEAD_PAGE_ID: [
                block("paragraph"),
                block("child_database", "db1", title="🗂 리드 파이프라인"),
            ]
        }
        notion = self.notion_with(tree)
        assert svc.find_pipeline_data_source_id(notion) == "lead-ds"
        notion.databases.retrieve.assert_called_once_with(database_id="db1")

    def test_finds_database_nested_in_columns(self):
        tree = {
            svc.LEAD_PAGE_ID: [block("column_list", "cl", has_children=True)],
            "cl": [block("column", "col", has_children=True)],
            "col": [block("child_database", "deep", title="🗂 리드 파이프라인")],
        }
        notion = self.notion_with(tree)
        assert svc.find_pipeline_data_source_id(notion) == "lead-ds"
        notion.databases.retrieve.assert_called_once_with(database_id="deep")

    def test_does_not_descend_into_child_pages(self):
        tree = {svc.LEAD_PAGE_ID: [block("child_page", "page", has_children=True)]}
        notion = self.notion_with(tree)
        with pytest.raises(RuntimeError):
            svc.find_pipeline_data_source_id(notion)
        assert notion.blocks.children.list.call_count == 1

    def test_missing_database_raises_with_env_hint(self):
        notion = self.notion_with({svc.LEAD_PAGE_ID: []})
        with pytest.raises(RuntimeError, match="HACKATHON_LEAD_DATA_SOURCE_ID"):
            svc.find_pipeline_data_source_id(notion)

    def test_env_override_skips_discovery(self, monkeypatch):
        monkeypatch.setenv("HACKATHON_LEAD_DATA_SOURCE_ID", "from-env")
        notion = MagicMock()
        assert svc.find_pipeline_data_source_id(notion) == "from-env"
        notion.blocks.children.list.assert_not_called()

    def search_result(self, *items):
        notion = MagicMock()
        notion.search.return_value = {"results": list(items)}
        return notion

    def item(self, title, item_id="ds", in_trash=False):
        return {"id": item_id, "title": [{"plain_text": title}], "in_trash": in_trash}

    def test_find_calendar_matches_exact_title_only(self):
        notion = self.search_result(
            self.item("짓다 운영 캘린더 (옛)", "old"),
            self.item("짓다 운영 캘린더", "new"),
        )
        assert svc.find_calendar_data_source_id(notion) == "new"

    def test_find_calendar_ignores_trashed(self):
        notion = self.search_result(self.item("짓다 운영 캘린더", in_trash=True))
        assert svc.find_calendar_data_source_id(notion) is None

    def test_require_raises_instead_of_creating(self):
        notion = self.search_result()
        with pytest.raises(RuntimeError, match="찾지 못했습니다"):
            svc.require_calendar_data_source_id(notion)
        notion.databases.create.assert_not_called()

    def test_sync_without_calendar_database_does_not_create_one(self):
        notion = self.search_result()
        with pytest.raises(RuntimeError):
            sync_leads_to_calendar(notion, TODAY)
        notion.databases.create.assert_not_called()
        notion.pages.create.assert_not_called()
        notion.data_sources.query.assert_not_called()


class TestClient:
    def test_uses_throttled_transport(self, monkeypatch):
        monkeypatch.setenv("NOTION_TOKEN", "t")
        with (
            patch.object(svc, "NotionClient") as client_cls,
            patch.object(svc, "build_client", return_value="throttled") as build,
        ):
            svc.new_notion_client()
        build.assert_called_once_with()
        assert client_cls.call_args.kwargs["client"] == "throttled"
        assert client_cls.call_args.kwargs["notion_version"] == "2025-09-03"
