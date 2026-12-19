"""
범용 봇 이벤트 핸들러 테스트
"""

import asyncio
import json
import threading
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.socket_mode.request import SocketModeRequest

from app import background, event_dedup, general
from app.socket_mode_handler import AsyncImmediateAckSocketModeHandler


async def authorize_stub(**kwargs):
    """토큰 검증 없이 인가된 것으로 처리한다"""
    return AuthorizeResult(
        enterprise_id=None,
        team_id="T1",
        bot_token="xoxb-test",
        bot_id="B1",
        bot_user_id="U0BOT",
    )


def build_general_app():
    """실제 Bolt 미들웨어를 태운 범용 봇 앱을 만든다"""
    app = AsyncApp(
        signing_secret="dummy",
        process_before_response=True,
        authorize=authorize_stub,
        request_verification_enabled=False,
    )
    general.register_general_handlers(app)
    return app


def event_body(event, event_id="Ev1", app_id="A1"):
    return {
        "team_id": "T1",
        "api_app_id": app_id,
        "type": "event_callback",
        "event_id": event_id,
        "event": event,
    }


async def dispatch(app, event, event_id="Ev1", app_id="A1"):
    body = event_body(event, event_id, app_id)
    await app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))


@pytest.fixture(autouse=True)
def fresh_events():
    event_dedup._processed_events.clear()
    yield
    event_dedup._processed_events.clear()


def dm_event(**overrides):
    """DM 메시지 이벤트를 만든다"""
    event = {
        "type": "message",
        "channel_type": "im",
        "channel": "D123",
        "user": "U1",
        "ts": "1234567890.123456",
        "text": "이번 주 할 일 정리해줘",
    }
    event.update(overrides)
    return event


@pytest.fixture
def mock_answer():
    with patch("app.general.answer", new_callable=AsyncMock) as answer, patch(
        "app.general._build_tools", new_callable=AsyncMock
    ) as build_tools:
        build_tools.return_value = []
        yield answer


@pytest.fixture
async def socket_handler(monkeypatch):
    responses = []
    handler = AsyncImmediateAckSocketModeHandler(build_general_app(), "xapp-test")

    async def send(message):
        responses.append(json.loads(message))

    monkeypatch.setattr(handler.client, "send_message", send)
    try:
        yield handler, responses
    finally:
        await handler.close_async()


async def test_events_ack_before_dispatch_and_release_task(socket_handler, mock_answer):
    handler, responses = socket_handler
    started, finish = asyncio.Event(), asyncio.Event()

    async def answer(*args, **kwargs):
        started.set()
        await finish.wait()

    mock_answer.side_effect = answer
    request = SocketModeRequest(
        type="events_api", envelope_id="E", payload=event_body(dm_event())
    )
    async with asyncio.timeout(3):
        await handler.handle(handler.client, request)
        assert responses == [{"envelope_id": "E"}]
        await started.wait()
        assert len(background._tasks) == 1
        finish.set()
        await asyncio.gather(*background._tasks)
    assert not background._tasks
    assert len(responses) == 1


async def test_interactive_ack_includes_listener_payload(socket_handler):
    handler, responses = socket_handler

    @handler.app.action("approve")
    async def approve(ack):
        await ack(text="확인")

    payload = {
        "type": "block_actions",
        "user": {"id": "U1"},
        "team": {"id": "T1"},
        "actions": [{"action_id": "approve", "type": "button"}],
    }
    request = SocketModeRequest(type="interactive", envelope_id="E", payload=payload)
    await handler.handle(handler.client, request)
    assert responses == [{"envelope_id": "E", "payload": {"text": "확인"}}]


async def test_wa_returns_results_and_errors_to_the_caller(socket_handler, monkeypatch):
    handler, responses = socket_handler
    replies = []
    calls = []
    loop_thread = threading.get_ident()

    async def receive(request):
        replies.append((await request.json())["text"])
        return web.Response(text="ok")

    def reset(repo, *, caller_slack_user_id):
        calls.append((repo, caller_slack_user_id, threading.get_ident()))
        if repo == "missing":
            raise RuntimeError("404 Not Found")
        if repo == "unchanged":
            return False
        return "완료"

    monkeypatch.setattr("scripts.reset_develop.main", reset)
    api = web.Application()
    api.router.add_post("/reply", receive)
    async with TestServer(api) as server:
        for text in ["rd repo", "reset-develop missing", "rd unchanged"]:
            payload = {
                "team_id": "T1",
                "user_id": "U1",
                "channel_id": "C1",
                "command": "/wa",
                "text": text,
                "response_url": str(server.make_url("/reply")),
            }
            request = SocketModeRequest(
                type="slash_commands", envelope_id=text, payload=payload
            )
            await handler.handle(handler.client, request)
            assert responses[-1]["envelope_id"] == text
            assert "중입니다" in responses[-1]["payload"]["text"]
            await asyncio.gather(*background._tasks)

    assert [repo for repo, _, _ in calls] == ["repo", "missing", "unchanged"]
    assert all(user == "U1" and thread != loop_thread for _, user, thread in calls)
    assert len(replies) == 2
    assert replies[0] == "완료"
    assert "404 Not Found" in replies[1]


async def test_retries_are_scoped_to_the_receiving_app(mock_answer):
    app = build_general_app()
    for _ in range(3):
        await dispatch(app, dm_event())
    mock_answer.assert_awaited_once()
    assert mock_answer.await_args.args[:4] == (
        "1234567890.123456",
        "D123",
        "U1",
        "이번 주 할 일 정리해줘",
    )
    assert mock_answer.await_args.args[7] == general.ROBOT_INSTRUCTIONS
    await dispatch(app, dm_event(), app_id="A2")
    await dispatch(app, dm_event(thread_ts="99.9"), event_id="Ev2")
    assert mock_answer.await_count == 3
    assert mock_answer.await_args.args[0] == "99.9"
    await dispatch(app, dm_event(), event_id=None)
    await dispatch(app, dm_event(), event_id=None)
    assert mock_answer.await_count == 5


async def test_dm_ignores_bot_edits_and_channel_posts(mock_answer):
    app = build_general_app()
    await dispatch(app, dm_event(bot_id="B9"), "bot")
    await dispatch(app, dm_event(subtype="message_changed"), "edit")
    await dispatch(app, dm_event(channel_type="channel", channel="C1"), "channel")
    mock_answer.assert_not_awaited()


@pytest.mark.parametrize(
    ("channel", "product"),
    [
        (general.SLACK_BUG_REPORT_CHANNEL_ID, "코들"),
        (general.SLACK_DEV_ENV_INFRA_BUG_CHANNEL_ID, None),
    ],
)
async def test_only_routes_top_level_bot_reports(channel, product):
    app = build_general_app()
    event = dm_event(
        channel_type="channel", channel=channel, ts="100.1", subtype="bot_message"
    )
    with patch("app.general.route_bug.route_bug") as route:
        await dispatch(app, dict(event, thread_ts="99.9"), "reply")
        await dispatch(app, dict(event, subtype="message_changed"), "edit")
        route.assert_not_awaited()
        await dispatch(app, event)
        route.assert_awaited_once()
        assert route.await_args.args[2] == product


async def test_athena_tool_posts_result_to_thread():
    """로봇의 Athena 도구는 결과 표를 질문 스레드에 올린다"""
    notion_factories = {
        name: (lambda *args, name=name, **kwargs: name)
        for name in (
            "get_create_notion_task_tool",
            "get_create_notion_follow_up_task_tool",
            "get_update_notion_task_deadline_tool",
            "get_update_notion_task_status_tool",
            "get_notion_page_tool",
        )
    }
    say = AsyncMock()
    with patch.object(general, "find_channel_task_list", return_value=None):
        with patch.multiple(general, **notion_factories):
            with patch.object(general, "_get_user_squad", AsyncMock(return_value=None)):
                tools = await general._build_tools(
                    AsyncMock(), "U1", "C123", "1700000000.000100", say
                )
    athena_tool = next(
        tool for tool in tools if getattr(tool, "name", "") == "execute_athena_query"
    )
    results = {
        "ResultSet": {
            "Rows": [
                {"Data": [{"VarCharValue": "dau"}]},
                {"Data": [{"VarCharValue": "1234"}]},
            ]
        }
    }

    with patch(
        "app.tools.athena_tools.athena.execute_and_wait",
        AsyncMock(return_value=results),
    ):
        await athena_tool.ainvoke(
            {
                "query": "SELECT 1",
                "database": "data_mart_prd",
                "show_result_to_user": True,
            }
        )

    assert say.await_count == 2  # 실행한 SQL, 결과 표
    assert all(
        call.kwargs["thread_ts"] == "1700000000.000100" for call in say.await_args_list
    )


async def test_수정_요청은_적은_문장을_그대로_쓰라는_안내와_함께_넘긴다():
    """[수정] 창의 글만 넘기면 에이전트가 적어 준 문장까지 다시 다듬는다"""
    app = AsyncMock()
    with patch.object(
        general, "_build_tools", AsyncMock(return_value=[])
    ), patch.object(general, "answer", AsyncMock()) as mock_answer:
        await general.get_draft_revise(app)(
            channel="C0CE8EQ3XK5",
            thread_ts="1793857410.183719",
            user="U1",
            text="안녕하세요.\n\n회의는 언제 마쳐요?",
            previous="본문:\n회의는 언제쯤 마치실 예정이신가요?",
            verbatim=True,
        )

    question = mock_answer.call_args.args[3]
    assert "[수정 창에 적은 글]\n안녕하세요.\n\n회의는 언제 마쳐요?\n" in question
    assert question.endswith("[앞 초안]\n본문:\n회의는 언제쯤 마치실 예정이신가요?")
    assert "보낼 문장을 적었다" in question
    assert "한 글자도 고치지" in question
    # 질문이 스레드 메시지가 아니라고 알려야 마지막 메시지를 질문으로 보고 자르지 않는다
    assert mock_answer.call_args.kwargs["asked_in_thread"] is False


def test_고칠_점을_골랐으면_적은_글을_본문에_옮기지_말라고_한다():
    question = general.revise_request("더 짧게", "본문:\n긴 글", verbatim=False)

    assert "고칠 점을 적었다" in question
    assert "그대로 옮기지" in question
    assert "한 글자도 고치지" not in question
