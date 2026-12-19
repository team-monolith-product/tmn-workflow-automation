"""
범용 봇 이벤트 핸들러 테스트
"""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest

from app import general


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
        authorize=authorize_stub,
        request_verification_enabled=False,
    )
    general.register_general_handlers(app)
    return app


async def dispatch(app, event):
    """이벤트를 앱에 흘려보내고 리스너가 끝날 때까지 기다린다"""
    # 중복 이벤트 필터에 걸리지 않도록 이벤트마다 다른 event_id를 만든다
    body = {
        "token": "x",
        "team_id": "T1",
        "api_app_id": "A1",
        "type": "event_callback",
        "event_time": 1,
        "event_id": "Ev" + "".join(f"{k}{v}" for k, v in sorted(event.items())),
        "event": event,
    }
    before = set(asyncio.all_tasks())
    await app.async_dispatch(
        AsyncBoltRequest(body=json.dumps(body), mode="socket_mode")
    )
    # Bolt는 리스너를 태스크로 띄우고 즉시 응답하므로 새로 생긴 태스크를 기다린다
    spawned = [
        t for t in asyncio.all_tasks() - before if t is not asyncio.current_task()
    ]
    if spawned:
        await asyncio.gather(*spawned)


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


class TestRunWaJob:
    """`/wa` 작업 결과 회신 테스트"""

    async def test_returns_string_to_caller(self):
        """작업이 문자열을 반환하면 실행한 사람에게 되돌려준다"""
        respond = AsyncMock()

        await general._run_wa_job(
            lambda: "이미 main 과 같습니다.", [], {}, "설명", respond
        )

        respond.assert_awaited_once_with("이미 main 과 같습니다.")

    async def test_keeps_non_string_result_silent(self):
        """문자열이 아닌 반환값은 회신 대상이 아니다"""
        respond = AsyncMock()

        await general._run_wa_job(lambda: True, [], {}, "설명", respond)

        assert not respond.called

    async def test_reports_failure_to_caller(self):
        """작업이 실패하면 파드 로그가 아니라 실행한 사람에게 알린다"""
        respond = AsyncMock()

        def fail():
            raise RuntimeError("404 Not Found")

        await general._run_wa_job(fail, [], {}, "develop 을 main 으로 초기화", respond)

        text = respond.await_args.args[0]
        assert "develop 을 main 으로 초기화 에 실패했습니다." in text
        assert "404 Not Found" in text


class TestGeneralBotDirectMessage:
    """DM 질문 처리 테스트 (실제 Bolt 미들웨어 경유)"""

    async def test_classic_dm(self, mock_answer):
        """스레드 없는 DM은 질문 메시지의 스레드에서 처리한다"""
        app = build_general_app()

        await dispatch(app, dm_event())

        assert mock_answer.call_args.args[:4] == (
            "1234567890.123456",
            "D123",
            "U1",
            "이번 주 할 일 정리해줘",
        )

    async def test_answers_with_data_analysis_guide(self, mock_answer):
        app = build_general_app()

        # 앞 테스트와 같은 이벤트면 중복 이벤트 필터에 걸리므로 ts를 바꾼다
        await dispatch(app, dm_event(ts="1234567891.000000"))

        assert mock_answer.call_args.args[7] == general.ROBOT_INSTRUCTIONS

    async def test_thread_reply(self, mock_answer):
        """스레드에서 이어진 질문은 그 스레드에서 처리한다"""
        app = build_general_app()

        await dispatch(
            app, dm_event(ts="1234567899.000000", thread_ts="1234567890.123456")
        )

        assert mock_answer.call_args.args[0] == "1234567890.123456"

    async def test_ignores_bot_and_edited_messages(self, mock_answer):
        """봇 메시지와 편집 이벤트는 무시한다 (무한 루프 방지)"""
        app = build_general_app()

        await dispatch(app, dm_event(bot_id="B9"))
        await dispatch(app, dm_event(subtype="message_changed"))

        assert not mock_answer.called

    async def test_ignores_channel_message(self, mock_answer):
        """채널 메시지는 DM 경로를 타지 않는다"""
        app = build_general_app()

        with patch("app.general.route_bug.route_bug", new_callable=AsyncMock):
            await dispatch(
                app,
                dm_event(
                    channel_type="channel",
                    channel=general.SLACK_BUG_REPORT_CHANNEL_ID,
                    subtype="bot_message",
                ),
            )

        assert not mock_answer.called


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
        await dispatch(app, dict(event, thread_ts="99.9"))
        await dispatch(app, dict(event, subtype="message_changed"))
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
