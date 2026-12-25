import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import os
from datetime import date, datetime, time, timedelta, timezone

from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from api.wantedspace import get_event_codes, get_workevent
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))
CONFIRMED_STATUSES = {"APPROVED", "INFORMED"}
VACATION_KEYWORDS = ("휴가", "연차", "반차")
PARTIAL_DAY_SUFFIXES = ("(오전)", "(오후)", "(시간)")
STATUS_TEXT = "휴가"
STATUS_EMOJI = ":palm_tree:"


def main() -> None:
    parser = argparse.ArgumentParser(description="휴가자 슬랙 상태 표시")
    parser.add_argument("--dry-run", action="store_true", help="콘솔 출력만")
    args = parser.parse_args()

    load_dotenv()
    now = datetime.now(KST)
    today = now.date().isoformat()
    events = get_workevent(type="range", start_date=today, end_date=today)["results"]
    kinds = {item["code"]: item["text"] for item in get_event_codes()}
    users = get_users_by_email(WebClient(token=os.environ["SLACK_BOT_TOKEN"]))
    targets = select_targets(users, get_vacation_ends(events, kinds, now))

    if args.dry_run:
        for user, end in targets:
            print(f"[dry-run] {user['real_name']}: {end:%Y-%m-%d %H:%M}까지")
        return
    set_vacation_statuses(
        WebClient(token=os.environ["SLACK_ADMIN_USER_TOKEN"]), targets
    )


def get_vacation_ends(
    events: list[dict], kinds: dict[str, str], now: datetime
) -> dict[str, datetime]:
    ends: dict[str, datetime] = {}
    for event in events:
        kind = kinds.get(event["wk_event"]) or event["event_name"]
        if event["status"] not in CONFIRMED_STATUSES or not event["email"]:
            continue
        if not any(keyword in kind for keyword in VACATION_KEYWORDS):
            continue
        start, end = get_vacation_window(event, kind, now.date())
        if start <= now < end:
            email = event["email"].casefold()
            ends[email] = max(end, ends.get(email, end))
    return ends


def get_vacation_window(
    event: dict, kind: str, today: date
) -> tuple[datetime, datetime]:
    if kind.endswith(PARTIAL_DAY_SUFFIXES):
        return (
            datetime.combine(today, time.fromisoformat(event["evt_start_time"]), KST),
            datetime.combine(today, time.fromisoformat(event["evt_end_time"]), KST),
        )
    first = date.fromisoformat(event["wk_start_date"])
    last = date.fromisoformat(event["wk_end_date"])
    return (
        datetime.combine(first, time.min, KST),
        datetime.combine(last + timedelta(days=1), time.min, KST),
    )


def select_targets(
    users: dict[str, dict], ends: dict[str, datetime]
) -> list[tuple[dict, datetime]]:
    return [
        (user, ends[email.casefold()])
        for email, user in users.items()
        if email.casefold() in ends
        and not user.get("deleted")
        and not user["profile"].get("status_text")
        and not user["profile"].get("status_emoji")
    ]


def set_vacation_statuses(
    client: WebClient, targets: list[tuple[dict, datetime]]
) -> None:
    errors = []
    for user, end in targets:
        try:
            client.users_profile_set(
                user=user["id"],
                profile={
                    "status_text": STATUS_TEXT,
                    "status_emoji": STATUS_EMOJI,
                    "status_expiration": int(end.timestamp()),
                },
            )
        except SlackApiError as error:
            if error.response["error"] == "cannot_update_admin_user":
                print(f"[휴가 상태] 관리자 계정이라 변경 불가: {user['id']}")
            else:
                errors.append(error)
    if errors:
        raise ExceptionGroup("휴가 상태 변경 실패", errors)


if __name__ == "__main__":
    main()
