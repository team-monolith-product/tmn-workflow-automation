"""
Slack API를 활용하는 Service Layer입니다.
"""

import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from cachetools import TTLCache
from slack_sdk import WebClient
from slack_sdk.web.async_client import AsyncWebClient


def escape(text: str) -> str:
    """슬랙 mrkdwn 에서 특수문자로 읽히는 것만 바꿉니다."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def is_slack_hosted_file(file: dict) -> bool:
    """슬랙에 실제로 올라가 봇이 내려받을 수 있는 파일이면 True 입니다.

    지운 파일(tombstone)·가려진 파일은 이름이나 주소가 없고, 외부 파일(구글 드라이브
    링크 등)은 주소가 슬랙 밖이라 봇 토큰을 실어 내려받으면 토큰이 샙니다.

    Args:
        file: conversations_replies 메시지의 files 항목

    Returns:
        bool: 이름과 슬랙 내려받기 주소가 있고 외부 파일이 아니면 True
    """
    return bool(
        file.get("name")
        and file.get("url_private_download")
        and not file.get("is_external")
    )


@dataclass(frozen=True)
class SlackThread:
    channel: str
    thread_ts: str
    question_ts: str | None
    messages: list[dict]


async def read_thread(
    client: AsyncWebClient, channel: str, thread_ts: str, question_ts: str | None
) -> SlackThread:
    pages = await client.conversations_replies(
        channel=channel, ts=thread_ts, limit=200, latest=question_ts, inclusive=True
    )
    messages = []
    async for page in pages:
        for message in page["messages"]:
            messages.append(message)
            if message["ts"] == question_ts:
                return SlackThread(channel, thread_ts, question_ts, messages)
    return SlackThread(channel, thread_ts, question_ts, messages)


def find_thread_ts_by_text(
    slack_client: WebClient,
    channel_id: str,
    search_texts: list[str],
    hours: int = 12,
) -> dict[str, str]:
    """
    채널에서 최근 N시간 이내 메시지 중 search_texts 항목을 포함한 메시지의 ts를 찾는다.

    Args:
        slack_client: Slack WebClient
        channel_id: 검색 대상 채널 ID
        search_texts: 메시지 본문에 포함되어야 할 텍스트 목록
        hours: 검색 시간 범위 (시간 단위)

    Returns:
        dict[str, str]: search_text -> thread_ts 매핑 (못 찾은 항목은 키 없음)
    """
    oldest = time.time() - 3600 * hours
    response = slack_client.conversations_history(
        channel=channel_id,
        oldest=str(int(oldest)),
        limit=200,
    )

    found: dict[str, str] = {}
    for message in response.get("messages", []):
        text = message.get("text", "")
        for search_text in search_texts:
            if search_text in found:
                continue
            if search_text in text:
                found[search_text] = message["ts"]
    return found


def _index_users(members: Iterable[dict]) -> dict[str, dict]:
    return {
        member["profile"]["email"]: member
        for member in members
        if (member.get("profile") or {}).get("email")
    }


def get_users_by_email(slack_client: WebClient) -> dict[str, dict]:
    return _index_users(
        member
        for page in slack_client.users_list(limit=200)
        for member in page["members"]
    )


def get_email_to_user_id(slack_client: WebClient) -> dict[str, str]:
    users = get_users_by_email(slack_client)
    return {email: member["id"] for email, member in users.items()}


# 입퇴사 등 사용자 정보 변경은 하루 단위로 반영합니다.
_cache_slack_users = TTLCache(maxsize=1, ttl=86400)


async def slack_users_list(client: AsyncWebClient) -> dict[str, Any]:
    """전체 Slack 사용자 목록을 조회하고 24시간 캐시합니다.

    Args:
        client: Slack 클라이언트
    Returns:
        dict[str, Any]: 모든 페이지의 사용자를 합친 members 목록
    """
    if "slack_users_list" in _cache_slack_users:
        return _cache_slack_users["slack_users_list"]

    members = []
    cursor = None
    while True:
        response = await client.users_list(limit=200, cursor=cursor)
        members.extend(response["members"])
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break

    result = {"members": members}
    _cache_slack_users["slack_users_list"] = result
    return result


async def get_users_by_email_async(slack_client: AsyncWebClient) -> dict[str, dict]:
    users = await slack_users_list(slack_client)
    return _index_users(users["members"])


async def get_email_to_user_id_async(slack_client: AsyncWebClient) -> dict[str, str]:
    """캐시된 전체 사용자 목록에서 이메일 → Slack UID 매핑을 만듭니다.

    Args:
        slack_client: Slack 클라이언트
    Returns:
        dict[str, str]: 이메일과 Slack User ID 매핑
    """
    users = await get_users_by_email_async(slack_client)
    return {email: member["id"] for email, member in users.items()}
