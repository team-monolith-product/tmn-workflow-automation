import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple

from dotenv import load_dotenv
from redis import Redis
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
SHOWN_KEY = "workflow_automation/workevent_status/shown"
DISMISSED_KEY = "workflow_automation/workevent_status/dismissed"
WORKING_TEXTS = {"외근", "재택", "휴일근로"}


class WorkStatus(NamedTuple):
    text: str
    emoji: str
    end: datetime | None


CLEARED_STATUS = WorkStatus("", "", None)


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
    statuses = get_work_statuses(events, kinds, now)

    if args.dry_run:
        for email, user in users.items():
            if status := statuses.get(email.casefold()):
                before = user["profile"].get("status_text") or "(없음)"
                print(f"[dry-run] {user['real_name']}: {before} -> {status.text}")
        return
    with Redis.from_url(
        os.environ.get("REDIS_URL", "redis://localhost:6379"),
        password=os.environ.get("REDIS_PASSWORD", ""),
        decode_responses=True,
    ) as store:
        targets = select_targets(store, users, statuses)
        set_statuses(
            WebClient(token=os.environ["SLACK_ADMIN_USER_TOKEN"]), store, targets
        )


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
            current = max(active, key=get_priority)
            statuses[email] = build_status(current.display, extend_end(current, own))
    return statuses


def get_priority(period: WorkPeriod) -> tuple[bool, bool, datetime]:
    """겹친 근태 중 보여줄 것을 고릅니다. 쉬는 일정, 시간이 정해진 근무, 늦게 끝나는 순입니다."""
    is_working = period.display[0] in WORKING_TEXTS
    is_partial = period.end.time() != time.min
    return not is_working, is_working and is_partial, period.end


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
    store: Redis, users: dict[str, dict], statuses: dict[str, WorkStatus]
) -> list[tuple[dict, WorkStatus]]:
    """상태를 새로 붙이거나 고치거나 지울 사람을 고릅니다.

    붙인 문구는 끝나는 시각까지 Redis 에 남습니다. 지금 상태가 그 문구와 다르면
    본인이 쓴 것이라 건드리지 않고, 비어 있으면 본인이 지운 것이라 다시 붙이지 않습니다.
    """
    targets = []
    for email, user in users.items():
        if user.get("deleted"):
            continue
        shown_key = f"{SHOWN_KEY}/{user['id']}"
        dismissed_key = f"{DISMISSED_KEY}/{user['id']}"
        shown = store.get(shown_key)
        text = user["profile"].get("status_text") or ""
        if (text or user["profile"].get("status_emoji")) and text != shown:
            store.delete(shown_key)
            continue
        if shown and not text:
            store.rename(shown_key, f"{dismissed_key}/{shown}")
        status = statuses.get(email.casefold(), CLEARED_STATUS)
        if status.text != text and not store.exists(f"{dismissed_key}/{status.text}"):
            targets.append((user, status))
    return targets


def set_statuses(
    client: WebClient, store: Redis, targets: list[tuple[dict, WorkStatus]]
) -> None:
    errors = []
    for user, status in targets:
        try:
            client.users_profile_set(
                user=user["id"],
                profile={
                    "status_text": status.text,
                    "status_emoji": status.emoji,
                    "status_expiration": (
                        int(status.end.timestamp()) if status.end else 0
                    ),
                },
            )
        except SlackApiError as error:
            if error.response["error"] == "cannot_update_admin_user":
                print(f"[근태 상태] 관리자 계정이라 변경 불가: {user['id']}")
            else:
                errors.append(error)
            continue
        shown_key = f"{SHOWN_KEY}/{user['id']}"
        if status.end:
            store.set(shown_key, status.text, exat=int(status.end.timestamp()))
        else:
            store.delete(shown_key)
    if errors:
        raise ExceptionGroup("근태 상태 변경 실패", errors)


if __name__ == "__main__":
    main()
