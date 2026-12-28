import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import json
import os
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from typing import TypedDict

from dotenv import load_dotenv
from redis import Redis
from requests import RequestException
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from api.wantedspace import get_workevent
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))


class Status(TypedDict):
    status_text: str
    status_emoji: str
    status_expiration: int


EMPTY = Status(status_text="", status_emoji="", status_expiration=0)


def active_statuses(events: list[dict], now: datetime) -> dict[str, Status]:
    today = now.date().isoformat()
    active: dict[str, Status] = {}
    for event in events:
        if event["status"] not in {"APPROVED", "INFORMED"} or not event.get("email"):
            continue
        code = event["wk_event"]
        if code.startswith("WNS_OUT_"):
            text, emoji = "외근 중", ":briefcase:"
        elif (
            code.startswith(("WNS_VACATION_", "WNS_PUBLIC_", "WNS_HEALTH_", "WNS_SP_"))
            and code != "WNS_SP_ABSENCE_UNPAID"
        ):
            text, emoji = "휴가 중", ":palm_tree:"
        else:
            continue
        if not event["wk_start_date"] <= today <= event["wk_end_date"]:
            continue
        start = datetime.combine(
            now.date(), time.fromisoformat(event["evt_start_time"]), KST
        )
        end = datetime.combine(
            now.date(), time.fromisoformat(event["evt_end_time"]), KST
        )
        if not start <= now < end:
            continue
        email = event["email"].strip().casefold()
        status = Status(
            status_text=text, status_emoji=emoji, status_expiration=int(end.timestamp())
        )
        if email not in active or priority(status) > priority(active[email]):
            active[email] = status
    return active


def priority(status: Status) -> tuple[bool, int]:
    return status["status_text"] == "휴가 중", status["status_expiration"]


def sync_statuses(
    bot: WebClient, writer: WebClient | None, store: Redis, now: datetime
) -> Counter[str]:
    try:
        events = get_workevent(type="day", date=now.date().isoformat())["results"]
    except RequestException as exc:
        raise RuntimeError(f"근태 조회 실패 ({type(exc).__name__})") from None
    active = active_statuses(events, now)
    counts: Counter[str] = Counter()
    for email, member in get_users_by_email(bot).items():
        if member.get("deleted") or member.get("is_bot"):
            continue
        user = member["id"]
        desired = active.pop(email.casefold(), EMPTY)
        key = f"workevent:status:{user}"
        saved = store.get(key)
        previous = json.loads(saved) if saved else EMPTY
        if desired == previous:
            continue
        try:
            profile = bot.users_info(user=user)["user"]["profile"]
            if {field: profile[field] for field in EMPTY} != previous:
                counts["preserved"] += 1
                continue
            if writer is not None:
                writer.users_profile_set(user=user, profile=desired)
                if desired == EMPTY:
                    store.delete(key)
                else:
                    store.set(
                        key, json.dumps(desired), exat=desired["status_expiration"]
                    )
            counts[desired["status_text"] or "cleared"] += 1
        except SlackApiError as exc:
            if exc.response.status_code == 429:
                raise
            counts[f"error:{exc.response['error']}"] += 1
    counts["unmatched"] = len(active)
    return counts


def main(*, dry_run: bool = False) -> None:
    token = os.getenv("SLACK_ROBOT_PROFILE_USER_TOKEN")
    if not dry_run and not token:
        print("SLACK_ROBOT_PROFILE_USER_TOKEN 미설정으로 근태 상태 동기화 생략")
        return
    bot = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    writer = None if dry_run else WebClient(token=token)
    with Redis.from_url(
        os.environ["REDIS_URL"],
        password=os.environ["REDIS_PASSWORD"],
        decode_responses=True,
    ) as store:
        counts = sync_statuses(bot, writer, store, datetime.now(KST))
    print(f"근태 상태 동기화 {dry_run=} {dict(counts)}")


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    main(dry_run=parser.parse_args().dry_run)
