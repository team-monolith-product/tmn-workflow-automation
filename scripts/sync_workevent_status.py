import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import json
import os
from collections import Counter
from datetime import datetime, time, timedelta, timezone
from threading import Lock
from typing import TypedDict

from dotenv import load_dotenv
from redis import Redis
from requests import RequestException
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from api.wantedspace import get_workevent
from service.presence import AWAY, CLOCKED_IN, OFF, WORKING, get_states_by_email
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))
PER_USER_ERRORS = {"cannot_update_admin_user", "not_allowed", "user_not_found"}
UNCERTAIN_WRITES = {"internal_error", "fatal_error", "partial_profile_set_failed"}
PRESENCE_STATUSES = {
    AWAY: ("자리비움 중", ":coffee:"),
    OFF: ("퇴근", ":house:"),
    WORKING: ("근무 중", ":large_green_circle:"),
    CLOCKED_IN: ("근무 중", ":large_green_circle:"),
}
PRESENCE_TEXTS = {text for text, _ in PRESENCE_STATUSES.values()}
SYNC_LOCK = Lock()


class Status(TypedDict):
    status_text: str
    status_emoji: str
    status_expiration: int


EMPTY = Status(status_text="", status_emoji="", status_expiration=0)


def leave_text(code: str) -> str:
    if code.endswith("_AM"):
        return "오전 휴가 중"
    if code.endswith("_PM"):
        return "오후 휴가 중"
    return "휴가 중"


def active_statuses(events: list[dict], now: datetime) -> dict[str, Status]:
    today = now.date().isoformat()
    day_start = datetime.combine(now.date(), time(), KST)
    active: dict[str, tuple[bool, int, str]] = {}
    for event in events:
        if event["status"] not in {"APPROVED", "INFORMED"} or not event.get("email"):
            continue
        code = event["wk_event"]
        if code.startswith("WNS_OUT_"):
            leave, text = False, "외근 중"
        elif (
            code.startswith(("WNS_VACATION_", "WNS_PUBLIC_", "WNS_HEALTH_", "WNS_SP_"))
            and code != "WNS_SP_ABSENCE_UNPAID"
        ):
            leave, text = True, leave_text(code)
        else:
            continue
        if not event["wk_start_date"] <= today <= event["wk_end_date"]:
            continue
        start, end = day_start, day_start + timedelta(days=1)
        if leave and code.endswith(("_AM", "_PM", "_TIME")):
            start = datetime.combine(
                now.date(), time.fromisoformat(event["evt_start_time"]), KST
            )
        if leave and code.endswith(("_AM", "_TIME")):
            end = datetime.combine(
                now.date(), time.fromisoformat(event["evt_end_time"]), KST
            )
        if not start <= now < end:
            continue
        email = event["email"].strip().casefold()
        candidate = leave, int(end.timestamp()), text
        if email not in active or candidate > active[email]:
            active[email] = candidate
    return {
        email: Status(
            status_text=text,
            status_emoji=":palm_tree:" if leave else ":briefcase:",
            status_expiration=expiration,
        )
        for email, (leave, expiration, text) in active.items()
    }


def add_presence(active: dict[str, Status], states: dict[str, str]) -> None:
    for email, state in states.items():
        text, emoji = PRESENCE_STATUSES[state]
        active.setdefault(
            email, Status(status_text=text, status_emoji=emoji, status_expiration=0)
        )


def status_key(user: str) -> str:
    return f"workevent:status:{user}"


def profile_status(profile: dict) -> Status | None:
    if any(profile.get(field) is None for field in EMPTY):
        return None
    return Status(
        status_text=profile["status_text"],
        status_emoji=profile["status_emoji"],
        status_expiration=profile["status_expiration"],
    )


def remember(store: Redis, user: str, *statuses: Status) -> None:
    key = status_key(user)
    owned = [status for status in statuses if status != EMPTY]
    if owned:
        expirations = [status["status_expiration"] for status in owned]
        store.set(
            key, json.dumps(owned), exat=max(expirations) if all(expirations) else None
        )
    else:
        store.delete(key)


def write_status(
    writer: WebClient,
    store: Redis,
    user: str,
    current: Status,
    desired: Status,
) -> None:
    if desired != EMPTY:
        remember(store, user, current, desired)
    try:
        writer.users_profile_set(user=user, profile=desired)
    except SlackApiError as exc:
        if (
            desired != EMPTY
            and exc.response.status_code < 500
            and exc.response["error"] not in UNCERTAIN_WRITES
        ):
            remember(store, user, current)
        raise
    if current != EMPTY:
        remember(store, user, desired)


def sync_member(
    bot: WebClient,
    writer: WebClient | None,
    store: Redis,
    member: dict,
    desired: Status,
    owned: list[Status],
) -> str | None:
    user = member["id"]
    current = profile_status(member["profile"])
    if current == desired and owned == [desired]:
        return None
    if owned or current is None or current == EMPTY:
        current = profile_status(bot.users_info(user=user)["user"]["profile"])
    if current is None:
        return "incomplete"
    if current != EMPTY and current not in owned:
        if owned and writer is not None:
            store.delete(status_key(user))
        return "preserved"
    if current == desired:
        if writer is not None and owned != [current]:
            remember(store, user, current)
        return None
    if writer is not None:
        write_status(writer, store, user, current, desired)
    return desired["status_text"] or "cleared"


def sync_statuses(
    bot: WebClient, writer: WebClient | None, store: Redis, now: datetime
) -> Counter[str]:
    today = now.date()
    try:
        events = get_workevent(type="day", date=today.isoformat())["results"]
    except RequestException as exc:
        raise RuntimeError(f"근태 조회 실패 ({type(exc).__name__})") from None
    active = active_statuses(events, now)
    presence_error = None
    try:
        add_presence(active, get_states_by_email(bot, today))
    except (OSError, ValueError, SlackApiError) as exc:
        presence_error = type(exc).__name__
    counts: Counter[str] = Counter()
    members = [
        (email, member)
        for email, member in get_users_by_email(bot).items()
        if not member.get("deleted") and not member.get("is_bot")
    ]
    keys = [status_key(member["id"]) for _, member in members]
    records = store.mget(keys) if keys else []
    for (email, member), saved in zip(members, records, strict=True):
        desired = active.pop(email.casefold(), EMPTY)
        if desired == EMPTY and not saved:
            continue
        owned = json.loads(saved) if saved else []
        if (
            presence_error
            and desired == EMPTY
            and any(status["status_text"] in PRESENCE_TEXTS for status in owned)
        ):
            continue
        try:
            result = sync_member(bot, writer, store, member, desired, owned)
        except SlackApiError as exc:
            if (
                exc.response.status_code != 200
                or exc.response["error"] not in PER_USER_ERRORS
            ):
                raise
            result = f"error:{exc.response['error']}"
        if result:
            counts[result] += 1
    counts["unmatched"] = len(active)
    if presence_error:
        raise RuntimeError(f"근무 상태 조회 실패 ({presence_error}) {dict(counts)}")
    return counts


def main(*, dry_run: bool = False) -> None:
    token = os.getenv("SLACK_ROBOT_PROFILE_USER_TOKEN", "").strip()
    if not token and not dry_run:
        print("SLACK_ROBOT_PROFILE_USER_TOKEN 미설정으로 근태 상태 동기화 생략")
        return
    bot = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
    writer = None if dry_run else WebClient(token=token)
    with SYNC_LOCK, Redis.from_url(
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
