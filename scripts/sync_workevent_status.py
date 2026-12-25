import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from api.wantedspace import get_event_codes, get_workevent
from service.business_days import is_business_day
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))
CONFIRMED_STATUSES = {"APPROVED", "INFORMED"}
VACATION = ("휴가", ":palm_tree:")
HOLIDAY_WORK = ("휴일근로", ":computer:")
STATUS_BY_KEYWORD = {
    "예비군": ("예비군", ":palm_tree:"),
    "민방위": ("민방위", ":palm_tree:"),
    "공가": VACATION,
    "휴가": VACATION,
    "연차": VACATION,
    "반차": VACATION,
    "병가": VACATION,
    "건강검진": VACATION,
    "외근": ("외근", ":car:"),
    "재택": ("재택", ":house:"),
    "휴일근로": HOLIDAY_WORK,
}
LOOKAHEAD_DAYS = 30
KOREAN_WEEKDAY = "월화수목금토일"
PARTIAL_DAY_SUFFIXES = ("(오전)", "(오후)", "(시간)")


class WorkStatus(NamedTuple):
    text: str
    emoji: str
    end: datetime


class WorkPeriod(NamedTuple):
    display: tuple[str, str]
    start: datetime
    end: datetime


def main() -> None:
    parser = argparse.ArgumentParser(description="휴가·외근 슬랙 상태 표시")
    parser.add_argument("--dry-run", action="store_true", help="콘솔 출력만")
    args = parser.parse_args()

    load_dotenv()
    now = datetime.now(KST)
    events = get_workevent(
        type="range",
        start_date=now.date().isoformat(),
        end_date=(now.date() + timedelta(days=LOOKAHEAD_DAYS)).isoformat(),
    )["results"]
    kinds = {item["code"]: item["text"] for item in get_event_codes()}
    users = get_users_by_email(WebClient(token=os.environ["SLACK_BOT_TOKEN"]))
    targets = select_targets(users, get_work_statuses(events, kinds, now))

    if args.dry_run:
        for user, status in targets:
            print(
                f"[dry-run] {user['real_name']}: {status.text}"
                f" {status.end:%Y-%m-%d %H:%M}까지"
            )
        return
    set_statuses(WebClient(token=os.environ["SLACK_ADMIN_USER_TOKEN"]), targets)


def get_work_statuses(
    events: list[dict], kinds: dict[str, str], now: datetime
) -> dict[str, WorkStatus]:
    periods: dict[str, list[WorkPeriod]] = defaultdict(list)
    for event in events:
        if event["status"] not in CONFIRMED_STATUSES or not event["email"]:
            continue
        kind = kinds.get(event["wk_event"]) or event["event_name"]
        display = get_display(kind)
        if display is None:
            print(f"[근태 상태] 등록되지 않은 근태 종류: {kind}")
            continue
        window = get_event_window(event, kind)
        periods[event["email"].casefold()].append(WorkPeriod(display, *window))

    statuses: dict[str, WorkStatus] = {}
    for email, own in periods.items():
        active = [period for period in own if period.start <= now < period.end]
        if active:
            current = max(active, key=lambda period: period.end)
            statuses[email] = build_status(current.display, extend_end(current, own))
    return statuses


def get_display(kind: str) -> tuple[str, str] | None:
    for keyword, display in STATUS_BY_KEYWORD.items():
        if keyword in kind:
            return display
    return None


def get_event_window(event: dict, kind: str) -> tuple[datetime, datetime]:
    first = date.fromisoformat(event["wk_start_date"])
    last = date.fromisoformat(event["wk_end_date"])
    if kind.endswith(PARTIAL_DAY_SUFFIXES):
        return (
            datetime.combine(first, time.fromisoformat(event["evt_start_time"]), KST),
            datetime.combine(last, time.fromisoformat(event["evt_end_time"]), KST),
        )
    return (
        datetime.combine(first, time.min, KST),
        datetime.combine(last + timedelta(days=1), time.min, KST),
    )


def extend_end(current: WorkPeriod, periods: list[WorkPeriod]) -> datetime:
    end = current.end
    if end.time() != time.min:
        return end
    for period in sorted(periods, key=lambda period: period.start):
        if period.display != current.display or period.end.time() != time.min:
            continue
        next_workday = end
        while current.display != HOLIDAY_WORK and not is_business_day(
            next_workday.date()
        ):
            next_workday += timedelta(days=1)
        if period.start <= next_workday:
            end = max(end, period.end)
    return end


def build_status(display: tuple[str, str], end: datetime) -> WorkStatus:
    text, emoji = display
    if end.time() != time.min:
        return WorkStatus(f"{end:%H:%M}까지 {text}", emoji, end)
    last = end.date() - timedelta(days=1)
    weekday = KOREAN_WEEKDAY[last.weekday()]
    return WorkStatus(f"{last.month}/{last.day}({weekday})까지 {text}", emoji, end)


def select_targets(
    users: dict[str, dict], statuses: dict[str, WorkStatus]
) -> list[tuple[dict, WorkStatus]]:
    return [
        (user, statuses[email.casefold()])
        for email, user in users.items()
        if email.casefold() in statuses
        and not user.get("deleted")
        and not user["profile"].get("status_text")
        and not user["profile"].get("status_emoji")
    ]


def set_statuses(client: WebClient, targets: list[tuple[dict, WorkStatus]]) -> None:
    errors = []
    for user, status in targets:
        try:
            client.users_profile_set(
                user=user["id"],
                profile={
                    "status_text": status.text,
                    "status_emoji": status.emoji,
                    "status_expiration": int(status.end.timestamp()),
                },
            )
        except SlackApiError as error:
            if error.response["error"] == "cannot_update_admin_user":
                print(f"[근태 상태] 관리자 계정이라 변경 불가: {user['id']}")
            else:
                errors.append(error)
    if errors:
        raise ExceptionGroup("근태 상태 변경 실패", errors)


if __name__ == "__main__":
    main()
