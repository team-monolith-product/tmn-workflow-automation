import re
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple

from slack_sdk import WebClient

from api.wantedspace import get_worktime

KST = timezone(timedelta(hours=9))
PRESENCE_CHANNEL_ID = "C02JX95U7AP"
WANTEDSPACE_BOT_USER_ID = "U0501UMAE01"
AWAY = "자리비움중"
OFF = "퇴근했습니다"
WORKING = "근무중"
CLOCKED_IN = "출근했습니다"
PRESENCE = re.compile(
    r"\*([^*\n]+)\*\s+(?:`(\d+)월 (\d+)일[^`\n]*`\s+)?\*?`?"
    rf"({AWAY}|{OFF}|{WORKING}|{CLOCKED_IN})"
)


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


def get_states_by_name(bot: WebClient, today: date) -> dict[str, str]:
    midnight = datetime.combine(today, time(), KST)
    messages = [
        message
        for page in bot.conversations_history(
            channel=PRESENCE_CHANNEL_ID, oldest=str(midnight.timestamp()), limit=200
        )
        for message in page["messages"]
    ]
    latest = {
        presence.name: presence
        for message in sorted(messages, key=lambda message: float(message["ts"]))
        if (presence := parse_presence(message))
    }
    return {
        name: presence.state
        for name, presence in latest.items()
        if presence.month_day in (None, (today.month, today.day))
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


def get_states_by_email(bot: WebClient, today: date) -> dict[str, str]:
    states = get_states_by_name(bot, today)
    if not states:
        return {}
    emails = match_emails(states, get_worktime(today.isoformat())["results"])
    if unidentified := len(states) - len(emails):
        print(f"근무 상태 대상을 특정하지 못함: {unidentified}명")
    return {email: states[name] for name, email in emails.items()}
