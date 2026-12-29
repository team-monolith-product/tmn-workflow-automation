import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import argparse
import json
import os
import re
from collections import Counter
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock
from typing import NamedTuple, TypedDict

from dotenv import load_dotenv
from redis import Redis
from requests import RequestException
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from api.wantedspace import get_workevent, get_worktime
from service.slack import get_users_by_email

KST = timezone(timedelta(hours=9))
PER_USER_ERRORS = {"cannot_update_admin_user", "not_allowed", "user_not_found"}
UNCERTAIN_WRITES = {"internal_error", "fatal_error", "partial_profile_set_failed"}
PRESENCE_CHANNEL_ID = "C02JX95U7AP"
WANTEDSPACE_BOT_USER_ID = "U0501UMAE01"
PRESENCE = re.compile(
    r"\*([^*\n]+)\*\s+(?:`(\d+)월 (\d+)일[^`\n]*`\s+)?\*?`?"
    r"(자리비움중|근무중|출근했습니다|퇴근했습니다)"
)
PRESENCE_STATUSES = {
    "자리비움중": ("자리비움 중", ":coffee:"),
    "퇴근했습니다": ("퇴근", ":house:"),
}
LEAVE_TEXT = "휴가 중"
SYNC_LOCK = Lock()


class Status(TypedDict):
    status_text: str
    status_emoji: str
    status_expiration: int


EMPTY = Status(status_text="", status_emoji="", status_expiration=0)


def active_statuses(events: list[dict], now: datetime) -> dict[str, Status]:
    today = now.date().isoformat()
    active: dict[str, tuple[bool, int]] = {}
    for event in events:
        if event["status"] not in {"APPROVED", "INFORMED"} or not event.get("email"):
            continue
        code = event["wk_event"]
        if code.startswith("WNS_OUT_"):
            leave = False
        elif (
            code.startswith(("WNS_VACATION_", "WNS_PUBLIC_", "WNS_HEALTH_", "WNS_SP_"))
            and code != "WNS_SP_ABSENCE_UNPAID"
        ):
            leave = True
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
        candidate = leave, int(end.timestamp())
        if email not in active or candidate > active[email]:
            active[email] = candidate
    return {
        email: Status(
            status_text=LEAVE_TEXT if leave else "외근 중",
            status_emoji=":palm_tree:" if leave else ":briefcase:",
            status_expiration=expiration,
        )
        for email, (leave, expiration) in active.items()
    }


class Presence(NamedTuple):
    name: str
    state: str
    month_day: tuple[int, int] | None


def parse_presence(message: dict) -> Presence | None:
    if message.get("user") != WANTEDSPACE_BOT_USER_ID:
        return None
    texts = [message.get("text")]
    for block in message.get("blocks", []):
        texts.append((block.get("text") or {}).get("text"))
    for attachment in message.get("attachments", []):
        texts += [attachment.get(field) for field in ("pretext", "text", "fallback")]
    match = PRESENCE.search("\n".join(text for text in texts if text))
    if match is None:
        return None
    name, month, day, state = match.groups()
    return Presence(name.strip(), state, (int(month), int(day)) if month else None)


def get_presence_states(bot: WebClient, today: date) -> dict[str, str]:
    midnight = datetime.combine(today, time(), KST)
    latest: dict[str, Presence] = {}
    for page in bot.conversations_history(
        channel=PRESENCE_CHANNEL_ID, oldest=str(midnight.timestamp()), limit=200
    ):
        for message in page["messages"]:
            if presence := parse_presence(message):
                latest.setdefault(presence.name, presence)
    return {
        name: presence.state
        for name, presence in latest.items()
        if presence.state in PRESENCE_STATUSES
        and presence.month_day in (None, (today.month, today.day))
    }


def match_emails(names: Iterable[str], worktimes: list[dict]) -> dict[str, str]:
    emails: dict[str, set[str]] = {}
    for worktime in worktimes:
        if worktime.get("email"):
            emails.setdefault(worktime["username"].strip(), set()).add(
                worktime["email"].strip().casefold()
            )
    return {
        name: next(iter(emails[name]))
        for name in names
        if len(emails.get(name, ())) == 1
    }


def add_presence(
    active: dict[str, Status], states: dict[str, str], today: date
) -> None:
    midnight = datetime.combine(today + timedelta(days=1), time(), KST)
    for email, state in states.items():
        if email in active and active[email]["status_text"] == LEAVE_TEXT:
            continue
        text, emoji = PRESENCE_STATUSES[state]
        active[email] = Status(
            status_text=text,
            status_emoji=emoji,
            status_expiration=int(midnight.timestamp()),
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
        store.set(
            key, json.dumps(owned), exat=max(s["status_expiration"] for s in owned)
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
    states = get_presence_states(bot, today)
    try:
        events = get_workevent(type="day", date=today.isoformat())["results"]
        worktimes = get_worktime(today.isoformat())["results"] if states else []
    except RequestException as exc:
        raise RuntimeError(f"근태 조회 실패 ({type(exc).__name__})") from None
    active = active_statuses(events, now)
    emails = match_emails(states, worktimes)
    add_presence(active, {emails[name]: states[name] for name in emails}, today)
    counts: Counter[str] = Counter()
    if unidentified := len(states) - len(emails):
        counts["presence_unidentified"] = unidentified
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
