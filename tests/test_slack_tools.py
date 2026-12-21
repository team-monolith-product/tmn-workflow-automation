"""구성원·이모지 조회 도구 테스트"""

from unittest.mock import AsyncMock, patch

import pytest

from app.tools.slack_tools import (
    _parse_message_link,
    get_list_members_tool,
    get_message_reactions_tool,
)


def _user(uid: str, name: str, **extra) -> dict:
    return {
        "id": uid,
        "name": uid.lower(),
        "profile": {"real_name": name, "email": f"{uid.lower()}@example.com"},
        **extra,
    }


USERS = {
    "members": [
        _user("U1", "가나다"),
        _user("U2", "라마바"),
        _user("U3", "사아자"),
        _user("U4", "게스트손님", is_restricted=True),
        _user("U5", "퇴사자", deleted=True),
        _user("UBOT", "어떤 봇", is_bot=True),
        _user("USLACKBOT", "Slackbot"),
        _user("U02J4QXLYDT", "숨길사람"),
    ]
}


@pytest.fixture
def users():
    with patch("app.tools.slack_tools.slack_users_list", AsyncMock(return_value=USERS)):
        yield


async def test_구성원은_봇_비활성을_빼고_게스트는_따로_센다(users):
    tool = get_list_members_tool(AsyncMock())

    result = await tool.ainvoke({})

    assert result.startswith("정식 구성원 3명, 게스트 1명")
    assert "가나다" in result
    assert "사아자" in result
    assert "게스트손님" not in result
    assert "퇴사자" not in result
    assert "어떤 봇" not in result


async def test_게스트를_넣으면_표시가_붙는다(users):
    tool = get_list_members_tool(AsyncMock())

    result = await tool.ainvoke({"include_guests": True})

    assert "게스트손님 |  |  | 게스트" in result
    assert "@example.com" not in result


def _client_with(message: dict, channel_members: list[str] | None = None) -> AsyncMock:
    client = AsyncMock()
    client.conversations_replies.return_value = {"messages": [message]}
    client.conversations_members.return_value = {
        "members": channel_members or ["U1", "U2", "U3", "U4", "U5", "UBOT"]
    }
    return client


async def test_링크가_없으면_스레드_원글에서_안_누른_사람을_찾는다(users):
    client = _client_with(
        {
            "ts": "1700000000.000100",
            "reactions": [
                {"name": "one", "count": 1, "users": ["U1"]},
                {"name": "two", "count": 2, "users": ["U1", "U4"]},
            ],
        }
    )
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    result = await tool.ainvoke({})

    client.conversations_replies.assert_awaited_once_with(
        channel="C01", ts="1700000000.000100", inclusive=True, limit=1
    )
    assert ":one: 1명: 가나다" in result
    assert ":two: 2명: 가나다, 게스트손님" in result
    assert "채널 멤버 중 안 누른 사람 2명" in result
    assert result.endswith("라마바, 사아자")


async def test_채널에_없는_사람은_안_누른_명단에_넣지_않는다(users):
    client = _client_with(
        {"ts": "1700000000.000100", "reactions": []}, channel_members=["U1", "U4"]
    )
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    result = await tool.ainvoke({})

    client.conversations_members.assert_awaited_once_with(
        channel="C01", limit=1000, cursor=None
    )
    assert result.endswith("안 누른 사람 2명 (봇·비활성 계정 제외): 가나다, 게스트손님")


async def test_채널_멤버는_모든_페이지를_모은다(users):
    client = _client_with({"ts": "1700000000.000100", "reactions": []})
    client.conversations_members.side_effect = [
        {"members": ["U1"], "response_metadata": {"next_cursor": "next"}},
        {"members": ["U2"], "response_metadata": {"next_cursor": ""}},
    ]
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    result = await tool.ainvoke({})

    assert result.endswith("2명 (봇·비활성 계정 제외): 가나다, 라마바")


async def test_링크를_주면_그_메시지를_보고_잘린_목록은_밝힌다(users):
    client = _client_with(
        {
            "ts": "1797487138.040059",
            "reactions": [{"name": "four", "count": 17, "users": ["U2"]}],
        }
    )
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    result = await tool.ainvoke(
        {"message_link": "https://x.slack.com/archives/C09/p1797487138040059"}
    )

    assert client.conversations_replies.await_args.kwargs["channel"] == "C09"
    assert "17명 중 1명만 알려줌" in result
    assert result.endswith("섞여 있을 수 있습니다.")


async def test_메시지를_못_찾으면_에러(users):
    client = _client_with({"ts": "1.000000"})
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    with pytest.raises(ValueError, match="메시지를 찾지 못했습니다"):
        await tool.ainvoke({})


async def test_숨길_사용자는_어느_명단에도_나오지_않는다(users):
    client = _client_with(
        {
            "ts": "1700000000.000100",
            "reactions": [{"name": "one", "count": 2, "users": ["U1", "U02J4QXLYDT"]}],
        },
        channel_members=["U1", "U2", "U02J4QXLYDT"],
    )
    reactions = await get_message_reactions_tool(
        client, "C01", "1700000000.000100"
    ).ainvoke({})
    members = await get_list_members_tool(AsyncMock()).ainvoke({})

    assert ":one: 1명: 가나다" in reactions
    assert "누른 사람 1명" in reactions
    assert reactions.endswith("안 누른 사람 1명 (봇·비활성 계정 제외): 라마바")
    assert "숨길사람" not in reactions + members
    assert "U02J4QXLYDT" not in reactions + members
    assert members.startswith("정식 구성원 3명")


def test_링크가_아니면_에러():
    with pytest.raises(ValueError, match="슬랙 메시지 링크가 아닙니다"):
        _parse_message_link("https://example.com")


async def test_봇이_누른_이모지는_누른_사람_수에_넣지_않는다(users):
    client = _client_with(
        {
            "ts": "1700000000.000100",
            "reactions": [{"name": "one", "count": 2, "users": ["U1", "UBOT"]}],
        }
    )
    tool = get_message_reactions_tool(client, "C01", "1700000000.000100")

    result = await tool.ainvoke({})

    assert "이모지를 하나라도 누른 사람 1명" in result
