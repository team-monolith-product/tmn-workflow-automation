"""
노션 「짓다 운영 캘린더」를 읽어 슬랙에 해커톤 운영 일정을 알린다.

- post_weekly_plan: 매주 금요일, 다음 주(월~일)에 시작하는 해커톤 계획
- post_tomorrow_reminder: 매일, 내일 시작하는 해커톤 확인 알림 (없으면 조용히 종료)

알림에는 해커톤명(없으면 기관명), 기관명, 인원, 시간만 담는다. 캘린더 DB는
scripts/sync_hackathon_calendar.py가 리드 파이프라인을 따라 채우고, 자체 해커톤은
사람이 직접 입력한다. 알림을 보내기 직전에 한 번 동기화를 돌려 표를 최신으로 맞추고
(--dry-run은 노션에 쓰지 않으므로 건너뛴다), 무산·보류·취소 행사는 알리지 않는다.
조회는 알림 기간의 행사만 서버에서 걸러 읽는다.

실행: python scripts/notify_hackathon_schedule.py {weekly|tomorrow} [--dry-run] [--date YYYY-MM-DD]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from slack_sdk import WebClient

from service.hackathon_calendar import (
    HackathonEvent,
    fetch_calendar_events,
    new_notion_client,
    sync_leads_to_calendar,
)

load_dotenv()

KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = "월화수목금토일"
UNDECIDED = "미정"
CHANNEL_ID = os.environ.get("HACKATHON_SCHEDULE_CHANNEL_ID", "C0CNSN4QBAQ")


def fmt_date(d: date) -> str:
    """5월 3일(금) 형식으로 바꾼다."""
    return f"{d.month}월 {d.day}일({WEEKDAYS[d.weekday()]})"


def fmt_when(event: HackathonEvent) -> str:
    """일정을 날짜·시각으로 보여준다. 시각이 없으면 시간 텍스트를 보조로 쓴다.

    시각이 있으면 「12월 2일(수) 10:00 ~ 12월 3일(목) 17:00」, 하루면
    「12월 2일(수) 10:00~17:00」이다. 시각도 텍스트도 없으면 「시간 미정」을 붙인다.
    """
    start, end = event.start, event.end
    start_at, end_at = event.start_time, event.end_time
    if start_at is None and end_at is None:
        day = (
            fmt_date(start) if start == end else f"{fmt_date(start)} ~ {fmt_date(end)}"
        )
        return f"{day} {event.duration or '시간 ' + UNDECIDED}"
    if start == end:
        times = f"{start_at:%H:%M}" if start_at else ""
        if end_at:
            times = f"{times}~{end_at:%H:%M}"
        return f"{fmt_date(start)} {times}".rstrip()
    left = fmt_date(start) + (f" {start_at:%H:%M}" if start_at else "")
    right = fmt_date(end) + (f" {end_at:%H:%M}" if end_at else "")
    return f"{left} ~ {right}"


def next_week_start(today: date) -> date:
    """today 다음에 오는 월요일. 월요일이면 7일 뒤."""
    return today + timedelta(days=7 - today.weekday())


def events_overlapping(
    events: list[HackathonEvent], window_start: date, window_end: date
) -> list[HackathonEvent]:
    """기간이 [window_start, window_end]와 겹치는 행사를 시작일순으로 돌려준다."""
    hits = [e for e in events if e.start <= window_end and e.end >= window_start]
    return sorted(hits, key=lambda e: (e.start, e.display_name))


def events_starting_on(events: list[HackathonEvent], day: date) -> list[HackathonEvent]:
    """day에 시작하는 행사를 돌려준다."""
    return sorted((e for e in events if e.start == day), key=lambda e: e.display_name)


def _event_block(event: HackathonEvent) -> str:
    """행사 하나를 해커톤명 줄과 기관명·인원·시간 줄로 만든다."""
    size = f"{event.size}명" if event.size is not None else UNDECIDED
    facts = []
    if event.client and event.client != event.display_name:
        facts.append(f"🏢 {event.client}")
    facts.append(f"👥 {size}")
    facts.append(f"⏰ {fmt_when(event)}")
    return f"• *<{event.url}|{event.display_name}>*\n    {' · '.join(facts)}"


def format_weekly_plan(events: list[HackathonEvent], week_start: date) -> str:
    """다음 주 운영 계획 메시지를 만든다."""
    week_end = week_start + timedelta(days=6)
    header = (
        f":calendar: *다음 주 해커톤 운영 계획* "
        f"({fmt_date(week_start)} ~ {fmt_date(week_end)})"
    )
    if not events:
        return f"{header}\n다음 주에 예정된 해커톤이 없습니다."
    return f"{header}\n\n" + "\n".join(_event_block(e) for e in events)


def format_tomorrow_reminder(events: list[HackathonEvent], tomorrow: date) -> str:
    """전날 확인 알림 메시지를 만든다."""
    header = (
        f":bell: *내일({fmt_date(tomorrow)}) 해커톤이 시작합니다.* "
        "준비 상태와 진행 여부를 확인해 주세요."
    )
    return f"{header}\n\n" + "\n".join(_event_block(e) for e in events)


def _run(mode: str, today: date, dry_run: bool) -> None:
    notion = new_notion_client()
    if not dry_run:
        counts = sync_leads_to_calendar(notion, today)
        print(f"[notify_hackathon_schedule] 동기화 직후 알림 준비: {counts}")

    if mode == "weekly":
        week_start = next_week_start(today)
        week_end = week_start + timedelta(days=6)
        events = events_overlapping(
            fetch_calendar_events(notion, week_start, week_end), week_start, week_end
        )
        text = format_weekly_plan(events, week_start)
    else:
        tomorrow = today + timedelta(days=1)
        events = events_starting_on(
            fetch_calendar_events(notion, tomorrow, tomorrow), tomorrow
        )
        if not events:
            print("[notify_hackathon_schedule] 내일 시작하는 해커톤 없음. 건너뜀.")
            return
        text = format_tomorrow_reminder(events, tomorrow)

    if dry_run:
        print("==== DRY RUN ====")
        print(text)
        return
    slack = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    slack.chat_postMessage(channel=CHANNEL_ID, text=text, unfurl_links=False)
    print(f"[notify_hackathon_schedule] {mode}: 슬랙 전송 완료 ({len(events)}건)")


def post_weekly_plan() -> None:
    """금요일 아침에 다음 주 해커톤 운영 계획을 올린다."""
    _run("weekly", datetime.now(KST).date(), dry_run=False)


def post_tomorrow_reminder() -> None:
    """내일 시작하는 해커톤이 있으면 전날 확인 알림을 올린다."""
    _run("tomorrow", datetime.now(KST).date(), dry_run=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="해커톤 운영 일정 슬랙 알림")
    parser.add_argument("mode", choices=["weekly", "tomorrow"])
    parser.add_argument("--dry-run", action="store_true", help="슬랙 전송 없이 출력만")
    parser.add_argument(
        "--date", type=date.fromisoformat, help="기준일(기본: 오늘 KST)"
    )
    args = parser.parse_args()
    _run(args.mode, args.date or datetime.now(KST).date(), args.dry_run)


if __name__ == "__main__":
    main()
