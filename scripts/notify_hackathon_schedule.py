"""
노션 「짓다 운영 캘린더」를 읽어 슬랙에 해커톤 운영 일정을 알린다.

- post_weekly_plan: 매주 금요일, 다음 주(월~일)에 운영하는 해커톤 계획
- post_tomorrow_reminder: 매일, 내일 시작하는 해커톤 확인 알림 (없으면 조용히 종료)

캘린더 DB는 scripts/sync_hackathon_calendar.py가 리드 파이프라인을 따라 채우고,
자체 해커톤은 사람이 직접 입력한다. 무산·보류·취소 행사는 알리지 않는다.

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
    KIND_OWN,
    HackathonEvent,
    fetch_calendar_events,
    new_notion_client,
)
from service.slack import get_email_to_user_id

load_dotenv()

KST = ZoneInfo("Asia/Seoul")
WEEKDAYS = "월화수목금토일"
UNDECIDED = "미정"
CHANNEL_ID = os.environ.get("HACKATHON_SCHEDULE_CHANNEL_ID", "C0CNSN4QBAQ")


def fmt_date(d: date) -> str:
    """5월 3일(금) 형식으로 바꾼다."""
    return f"{d.month}월 {d.day}일({WEEKDAYS[d.weekday()]})"


def fmt_period(start: date, end: date) -> str:
    """하루면 날짜 하나, 아니면 시작~종료 범위로 바꾼다."""
    if start == end:
        return fmt_date(start)
    return f"{fmt_date(start)} ~ {fmt_date(end)}"


def next_week_start(today: date) -> date:
    """today 다음에 오는 월요일. 월요일이면 7일 뒤."""
    return today + timedelta(days=7 - today.weekday())


def events_overlapping(
    events: list[HackathonEvent], window_start: date, window_end: date
) -> list[HackathonEvent]:
    """기간이 [window_start, window_end]와 겹치는 행사를 시작일순으로 돌려준다."""
    hits = [e for e in events if e.start <= window_end and e.end >= window_start]
    return sorted(hits, key=lambda e: (e.start, e.title))


def events_starting_on(events: list[HackathonEvent], day: date) -> list[HackathonEvent]:
    """day에 시작하는 행사를 돌려준다."""
    return sorted((e for e in events if e.start == day), key=lambda e: e.title)


def _assignee_text(event: HackathonEvent, email_to_user_id: dict[str, str]) -> str:
    """담당자를 슬랙 멘션으로, 매칭이 없으면 이름으로 표기한다."""
    names = []
    for person in event.assignees:
        user_id = email_to_user_id.get(person["email"] or "")
        names.append(f"<@{user_id}>" if user_id else (person["name"] or "이름 없음"))
    return ", ".join(names)


def _event_block(event: HackathonEvent, email_to_user_id: dict[str, str]) -> str:
    """행사 하나를 세 줄(행사 이름 / 업체·일정·장소·규모·시간 / 담당·진행상태)로 만든다."""
    tag = " `자체`" if event.kind == KIND_OWN else ""
    size = f"{event.size}명" if event.size is not None else UNDECIDED
    company = [] if event.client == event.title else [f"🏢 {event.client or UNDECIDED}"]
    facts = " · ".join(
        [
            *company,
            f"📅 {fmt_period(event.start, event.end)}",
            f"📍 {event.place or UNDECIDED}",
            f"👥 {size}",
            f"⏰ {event.duration or UNDECIDED}",
        ]
    )
    owners = []
    if event.assignees:
        owners.append(f"담당 {_assignee_text(event, email_to_user_id)}")
    if event.status:
        owners.append(f"진행상태 {event.status}")
    lines = [f"• *<{event.url}|{event.title}>*{tag}", f"    {facts}"]
    if owners:
        lines.append(f"    {' · '.join(owners)}")
    return "\n".join(lines)


def format_weekly_plan(
    events: list[HackathonEvent],
    week_start: date,
    email_to_user_id: dict[str, str],
) -> str:
    """다음 주 운영 계획 메시지를 만든다."""
    week_end = week_start + timedelta(days=6)
    header = (
        f":calendar: *다음 주 해커톤 운영 계획* "
        f"({fmt_date(week_start)} ~ {fmt_date(week_end)})"
    )
    if not events:
        return f"{header}\n다음 주에 예정된 해커톤이 없습니다."
    blocks = [_event_block(e, email_to_user_id) for e in events]
    return f"{header}\n\n" + "\n".join(blocks)


def format_tomorrow_reminder(
    events: list[HackathonEvent],
    tomorrow: date,
    email_to_user_id: dict[str, str],
) -> str:
    """전날 확인 알림 메시지를 만든다."""
    header = (
        f":bell: *내일({fmt_date(tomorrow)}) 해커톤이 시작합니다.* "
        "준비 상태와 진행 여부를 확인해 주세요."
    )
    blocks = [_event_block(e, email_to_user_id) for e in events]
    return f"{header}\n\n" + "\n".join(blocks)


def _run(mode: str, today: date, dry_run: bool) -> None:
    notion = new_notion_client()

    if mode == "weekly":
        week_start = next_week_start(today)
        week_end = week_start + timedelta(days=6)
        events = events_overlapping(
            fetch_calendar_events(notion, week_start, week_end), week_start, week_end
        )
    else:
        tomorrow = today + timedelta(days=1)
        events = events_starting_on(
            fetch_calendar_events(notion, tomorrow, tomorrow), tomorrow
        )
        if not events:
            print("[notify_hackathon_schedule] 내일 시작하는 해커톤 없음. 건너뜀.")
            return

    slack = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    email_to_user_id = get_email_to_user_id(slack)
    if mode == "weekly":
        text = format_weekly_plan(events, week_start, email_to_user_id)
    else:
        text = format_tomorrow_reminder(events, tomorrow, email_to_user_id)

    if dry_run:
        print("==== DRY RUN ====")
        print(text)
        return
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
