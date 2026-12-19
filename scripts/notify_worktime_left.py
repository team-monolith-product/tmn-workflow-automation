import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import calendar
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import tabulate
from dotenv import load_dotenv
from slack_sdk import WebClient

from api.wantedspace import get_workevent, get_worktime
from service.business_days import get_business_days_in_range
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))

# wide chars 모드 활성화 (한글 폭 계산에 wcwidth 사용)
tabulate.WIDE_CHARS_MODE = True

# 환경 변수 로드
load_dotenv()

CHANNEL_ID: str = "C08EUJJSZF1"
REQUIRED_DAILY_MINUTES = 8 * 60  # 하루 근무시간(480분)

# 근무 현황 표에서 제외할 이름 목록
EXCLUDED_NAMES: set[str] = {
    "David Eom",
    "고려대학교 HPIC 연구원",
    "엄은상",
    "자흐라",
    "이의찬",
    "류승찬",
}


def main() -> None:
    """
    --dry-run 옵션이 주어지면 실제 메시지 전송 없이 콘솔에만 출력합니다.

    변경점:
      - 컬럼 헤더를 짧게: ["이름", "잔여", "오늘", "예정"]
      - 세로줄 없이, 각 행 사이 가로줄만 표시
    """

    parser = argparse.ArgumentParser(description="근무 시간 알림 스크립트")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="메시지를 Slack에 전송하지 않고 콘솔에만 출력합니다.",
    )
    args = parser.parse_args()

    notify_worktime_left(
        WebClient(token=os.environ.get("SLACK_BOT_TOKEN")),
        datetime.now(KST).date(),
        dry_run=args.dry_run,
    )


def notify_worktime_left(
    slack_client: WebClient, today: date, *, dry_run: bool = False
) -> None:
    users = get_users_by_email(slack_client)
    month_start = today.replace(day=1)
    month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
    business_days = get_business_days_in_range(
        month_start, month_end + timedelta(days=1)
    )

    email_to_worktime: dict[str, int] = defaultdict(int)
    for day in range(1, today.day):
        date_str = today.replace(day=day).strftime("%Y-%m-%d")
        time.sleep(2)  # rate-limit 대비
        worktime_data = get_worktime(date_str)
        for result in worktime_data.get("results", []):
            email = result.get("email")
            if email:
                email_to_worktime[email.casefold()] += result.get("wk_time", 0)

    events_by_email: dict[str, list[dict]] = defaultdict(list)
    workevent = get_workevent(date=month_start.isoformat(), type="month")
    for event in workevent["results"]:
        if email := event.get("email"):
            events_by_email[email.casefold()].append(event)

    table_data = []
    for email, user_info in users.items():
        real_name = user_info.get("real_name")
        if not user_info["id"] or not real_name or real_name in EXCLUDED_NAMES:
            continue

        key = email.casefold()
        hours, leave, future = calculate_worktime(
            today, business_days, email_to_worktime[key], events_by_email[key]
        )
        table_data.append(
            [
                real_name,
                f"{hours:.1f}h",
                "" if not leave else "반차" if leave < 1 else "휴가",
                f"{future:.1f} 일" if future else "",
            ]
        )

    # 이름 순 정렬
    table_data.sort(key=lambda row: row[0])

    # 표 헤더를 최대한 짧게
    headers = ["이름", "잔여", "오늘", "예정"]
    basic_table = tabulate.tabulate(table_data, headers=headers, tablefmt="simple")

    # 세로줄 없이, 각 행 뒤에 가로줄 추가
    ascii_table = insert_horizontal_lines(basic_table)

    if table_data:
        if dry_run:
            print("=== DRY RUN MODE (short headers, row lines) ===")
            print(f"채널: {CHANNEL_ID}")
            print("결과:\n", ascii_table)
            print("==========================================")
        else:
            code_block = f"```{ascii_table}```"
            slack_client.chat_postMessage(
                channel=CHANNEL_ID,
                text="근무 현황(간소화)",
                blocks=[
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": code_block},
                    }
                ],
            )
    else:
        print("No data to display.")


def insert_horizontal_lines(table_str: str) -> str:
    """
    simple 포맷 + 각 행 사이에 가로줄 삽입
    """
    lines = table_str.split("\n")
    if not lines:
        return table_str

    max_len = max(len(ln) for ln in lines)
    line_sep = "-" * max_len

    new_lines = []
    for ln in lines:
        new_lines.append(ln)
        new_lines.append(line_sep)

    return "\n".join(new_lines)


def calculate_worktime(
    today: date, business_days: list[date], worked_minutes: int, events: list[dict]
) -> tuple[float, float, float]:
    leave: dict[date, float] = defaultdict(float)
    for event in events:
        if not event.get("wk_start_date") or not event.get("wk_end_date"):
            continue
        start = date.fromisoformat(event["wk_start_date"])
        end = date.fromisoformat(event["wk_end_date"])
        weekdays = get_business_days_in_range(
            start, end + timedelta(days=1), exclude_holidays=False
        )
        if not weekdays:
            continue
        fraction = float(event.get("wk_counted_days", 0)) / len(weekdays)
        for day in weekdays:
            if (day.year, day.month) == (today.year, today.month):
                leave[day] = min(leave[day] + fraction, 1.0)

    used = future = 0.0
    for day, value in sorted(leave.items()):
        if value <= 0:
            continue
        if day < today:
            used += value
        elif day > today:
            future += value

    current = max(leave[today], 0.0)
    required = len(business_days) * REQUIRED_DAILY_MINUTES
    vacation_minutes = (used + current + future) * REQUIRED_DAILY_MINUTES
    required = max(required - vacation_minutes, 0)
    remaining = max(required - worked_minutes, 0)
    days_left = 0.0
    for day in business_days:
        if day >= today:
            days_left += 1.0 - leave[day]
    hours = remaining / (days_left * 60) if days_left else 0.0
    return hours, current, future


if __name__ == "__main__":
    main()
