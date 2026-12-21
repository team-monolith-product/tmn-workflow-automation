"""
에이전트가 슬랙에 글을 올리고, 구성원과 이모지를 조회하는 도구입니다.

보통 답변은 도구 없이 스레드에 답글로 남습니다. 채널 새 글 도구는 공지처럼 채널
본문에 보여야 할 때만 씁니다. 예약 작업의 정기 공지가 주로 씁니다.

구성원·이모지 도구는 "투표 안 한 사람"처럼 명단을 대조하는 질문에 씁니다.
"""

import re

from langchain_core.tools import StructuredTool, tool
from slack_sdk.web.async_client import AsyncWebClient

from service.slack import slack_users_list

HIDDEN_USER_IDS: frozenset[str] = frozenset({"U02J4QXLYDT"})


def get_post_channel_message_tool(
    client: AsyncWebClient, channel: str
) -> StructuredTool:
    """지금 채널에 새 글을 올리는 도구를 돌려줍니다.

    Args:
        client: 슬랙 클라이언트
        channel: 글을 올릴 채널 ID. 지금 대화 중인 채널만 줍니다.

    Returns:
        StructuredTool: 채널 새 글 도구
    """

    @tool
    async def post_channel_message(text: str) -> str:
        """
        이 채널에 스레드 답글이 아니라 새 글로 메시지를 올립니다. 공지처럼
        채널에서 바로 보여야 할 때만 씁니다 -- 사용자나 예약 요청이 채널에
        올리라고 했을 때. 보통 답변은 이 도구 없이 그냥 답하면 스레드에 남습니다.

        사람·그룹 멘션은 슬랙 원문 형식(<@U...>, <!subteam^S...>)으로 씁니다.

        Args:
            text: 올릴 메시지. 슬랙 mrkdwn

        Returns:
            올린 글의 링크
        """
        posted = await client.chat_postMessage(channel=channel, text=text)
        link = await client.chat_getPermalink(channel=channel, message_ts=posted["ts"])
        return f"채널에 올렸습니다: {link['permalink']}"

    return post_channel_message


async def _active_members(client: AsyncWebClient) -> list[dict]:
    """탈퇴 계정, 봇, 숨길 사용자(HIDDEN_USER_IDS)를 뺀 슬랙 사용자를 이름순으로 돌려줍니다.

    Args:
        client: 슬랙 클라이언트

    Returns:
        list[dict]: 슬랙 사용자 객체 목록. 게스트(is_restricted)도 들어 있습니다
    """
    return sorted(
        (
            member
            for member in (await slack_users_list(client))["members"]
            if not member.get("deleted")
            and not member.get("is_bot")
            and member["id"] != "USLACKBOT"
            and member["id"] not in HIDDEN_USER_IDS
        ),
        key=lambda m: m["profile"].get("real_name") or m["name"],
    )


def _name(member: dict) -> str:
    """사람이 읽는 이름. 실명이 없으면 슬랙 아이디를 씁니다."""
    return member["profile"].get("real_name") or member["name"]


def _parse_message_link(link: str) -> tuple[str, str]:
    """슬랙 메시지 링크에서 채널 ID와 메시지 ts 를 꺼냅니다.

    Args:
        link: https://xxx.slack.com/archives/C.../p1797487138040059 형식 링크

    Returns:
        tuple[str, str]: (채널 ID, 메시지 ts)
    """
    match = re.search(r"/archives/([A-Z0-9]+)/p(\d{10})(\d{6})", link)
    if not match:
        raise ValueError(f"슬랙 메시지 링크가 아닙니다: {link}")
    return match.group(1), f"{match.group(2)}.{match.group(3)}"


async def _channel_member_ids(client: AsyncWebClient, channel: str) -> set[str]:
    """채널에 들어가 있는 사용자 ID를 모두 모읍니다.

    Args:
        client: 슬랙 클라이언트
        channel: 채널 ID

    Returns:
        set[str]: 채널 멤버 ID. 봇과 비활성 계정도 들어 있습니다
    """
    ids: set[str] = set()
    cursor = None
    while True:
        response = await client.conversations_members(
            channel=channel, limit=1000, cursor=cursor
        )
        ids.update(response["members"])
        cursor = (response.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return ids


def get_list_members_tool(client: AsyncWebClient) -> StructuredTool:
    """팀모노리스 슬랙 구성원 목록을 돌려주는 도구를 만듭니다.

    Args:
        client: 슬랙 클라이언트

    Returns:
        StructuredTool: 구성원 조회 도구
    """

    @tool
    async def list_slack_members(include_guests: bool = False) -> str:
        """
        팀모노리스 슬랙 워크스페이스의 현재 구성원 목록과 인원수를 조회합니다.
        "전체 인원 몇 명이야", "구성원 목록 보여줘"처럼 사람 수나 명단을 물을 때 씁니다.
        탈퇴(비활성)한 계정과 봇은 뺍니다.

        Args:
            include_guests: 게스트(외부 협력자) 계정도 넣을지. 기본은 정식 구성원만

        Returns:
            인원수와 이름·표시 이름·직함·이메일 목록
        """
        members = await _active_members(client)
        full = [m for m in members if not m.get("is_restricted")]
        guests = [m for m in members if m.get("is_restricted")]
        shown = members if include_guests else full

        rows = "\n".join(
            " | ".join(
                [
                    _name(m),
                    m["profile"].get("display_name", ""),
                    m["profile"].get("title", ""),
                    m["profile"].get("email", ""),
                ]
                + (["게스트"] if m.get("is_restricted") else [])
            )
            for m in shown
        )
        return (
            f"정식 구성원 {len(full)}명, 게스트 {len(guests)}명 (봇·비활성 계정 제외)\n"
            f"이름 | 표시 이름 | 직함 | 이메일\n{rows}"
        )

    return list_slack_members


def get_message_reactions_tool(
    client: AsyncWebClient, channel: str, thread_ts: str
) -> StructuredTool:
    """메시지에 누가 어떤 이모지를 눌렀는지, 채널 멤버 중 누가 안 눌렀는지 보는 도구를 만듭니다.

    Args:
        client: 슬랙 클라이언트
        channel: 지금 대화 중인 채널 ID
        thread_ts: 지금 스레드의 원글 ts. 링크가 없으면 이 글을 봅니다

    Returns:
        StructuredTool: 이모지 조회 도구
    """

    @tool
    async def get_message_reactions(message_link: str | None = None) -> str:
        """
        슬랙 메시지에 달린 이모지(리액션)를 이모지별로 누가 눌렀는지 보여주고,
        그 메시지가 있는 채널의 멤버 중 아무 이모지도 안 누른 사람 명단도 함께 줍니다.
        "투표 안 한 사람", "이모지 누가 눌렀어", "몇 명 확인했어" 같은 질문에 씁니다.
        명단 대조는 이 도구가 이미 해 두었으니 결과를 그대로 옮깁니다.

        Args:
            message_link: 볼 메시지의 슬랙 링크. 비우면 지금 스레드의 원글을 봅니다

        Returns:
            이모지별 누른 사람과 안 누른 채널 멤버 명단
        """
        target_channel, ts = (
            _parse_message_link(message_link) if message_link else (channel, thread_ts)
        )
        replies = await client.conversations_replies(
            channel=target_channel, ts=ts, inclusive=True, limit=1
        )
        message = next((m for m in replies["messages"] if m["ts"] == ts), None)
        if message is None:
            raise ValueError(f"메시지를 찾지 못했습니다: {target_channel} {ts}")

        members = await _active_members(client)
        names = {m["id"]: _name(m) for m in members}
        reactions = message.get("reactions", [])

        lines = []
        reacted: set[str] = set()
        for reaction in reactions:
            users = [u for u in reaction["users"] if u not in HIDDEN_USER_IDS]
            count = reaction["count"] - (len(reaction["users"]) - len(users))
            reacted.update(users)
            cut = (
                f" (슬랙이 {count}명 중 {len(users)}명만 알려줌)"
                if count > len(users)
                else ""
            )
            who = ", ".join(names.get(u, u) for u in users)
            lines.append(f":{reaction['name']}: {count}명{cut}: {who}")

        in_channel = await _channel_member_ids(client, target_channel)
        missing = [
            _name(m)
            for m in members
            if m["id"] in in_channel and m["id"] not in reacted
        ]
        body = "\n".join(lines) if lines else "이모지가 없습니다."
        return (
            f"{body}\n\n"
            f"이모지를 하나라도 누른 사람 {len(reacted)}명\n"
            f"채널 멤버 중 안 누른 사람 {len(missing)}명 (봇·비활성 계정 제외): "
            + ", ".join(missing)
        )

    return get_message_reactions
