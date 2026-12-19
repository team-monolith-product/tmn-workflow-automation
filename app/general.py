"""
범용 봇 이벤트 핸들러들
"""

import asyncio

import psycopg
from cachetools import TTLCache
from slack_sdk.web.async_client import AsyncWebClient

from service.config import Squad, load_config
from service.slack import SlackThread, read_thread
from service.slack_task_list import find_channel_task_list

from . import analyze_oom, route_bug
from .common import (
    answer,
    get_create_notion_follow_up_task_tool,
    get_create_notion_task_tool,
    get_notion_page_tool,
    get_update_notion_task_deadline_tool,
    get_update_notion_task_status_tool,
    get_web_page_from_url,
    search_tool,
)
from .event_dedup import is_duplicate_event
from .hackathon_inquiry import get_hackathon_tools
from .knowledge import get_knowledge_channel_tools, get_knowledge_query_tools
from .ops_mail import get_ops_mail_tools
from .sms import get_draft_sms_tool
from .task_list import get_enable_task_list_tools, get_task_list_write_tools
from .tools.athena_tools import get_execute_athena_query_tool
from .tools.data_guide import DATA_GUIDE
from .tools.python_tools import get_execute_python_tool
from .tools.redash_tools import (
    list_redash_dashboards,
    read_redash_dashboard,
    read_redash_query,
)
from .wa import handle_wa

# 상수들
# Notion API 2025-09-03 버전부터 data_source_id를 직접 사용
DATA_SOURCE_ID: str = "3e050c5a-11f3-4a3e-b6d0-498fe06c9d7b"  # 작업 DB (기본값)
PROJECT_DATA_SOURCE_ID: str = "1023943f-84d1-4223-a5a6-0c26e22d09f0"  # 프로젝트 DB

# 결과가 슬랙 스레드로 가는 로봇에만 맞는 안내. MCP 에는 스레드도 파이썬 도구도 없다.
ROBOT_INSTRUCTIONS: str = DATA_GUIDE + (
    "\n"
    "**중요**: 사용자에게 쿼리 결과를 보여주고 싶을 때:\n"
    "- execute_athena_query 도구를 호출할 때 반드시 show_result_to_user=True를 설정해야 합니다.\n"
    "- 이 값이 true일 때만 사용자가 Slack에서 결과를 볼 수 있습니다.\n"
    "- 절대로 직접 표를 작성하여 답변하지 마세요. 반드시 show_result_to_user=True를 사용하세요.\n"
    "\n"
    "**파이썬 실행**:\n"
    "- 집계·대조·명단 추출·시각화는 execute_python 도구를 사용하세요.\n"
    "- 파이썬 코드를 실행하고, 차트를 그리면 슬랙에 자동으로 업로드합니다.\n"
    "- 코드 내에서 `execute_athena_query(query, database)` 함수를 직접 호출할 수 있습니다.\n"
    "- plt.savefig()나 plt.show()를 호출하지 마세요. 자동으로 처리됩니다.\n"
    "- CSV·엑셀·ZIP 등 결과 파일은 코드 안에서 `upload_file(filename, data)`로 스레드에 직접 첨부하세요. 드라이브·S3 링크를 요청하지 마세요.\n"
    "- 쿼리 작성 시 Athena(Presto) SQL 문법을 사용합니다.\n"
)

# 유저그룹 멤버 캐시 (1시간 TTL)
_cache_usergroup_members: TTLCache = TTLCache(maxsize=20, ttl=3600)


async def _get_user_squad(client: AsyncWebClient, user_id: str | None) -> Squad | None:
    """사용자가 속한 스쿼드를 결정합니다.

    각 스쿼드의 Slack usergroup 멤버 목록을 조회하여
    사용자가 포함된 첫 번째 스쿼드를 반환합니다.
    """
    if user_id is None:
        return None

    config = load_config()

    # 사용자별 오버라이드 확인 (복수 스쿼드 소속 시 우선 스쿼드 지정)
    if user_id in config.squad_overrides:
        return config.squad_overrides[user_id]

    for squad in config.squads:
        if squad.slack_usergroup_id is None:
            continue
        cache_key = f"usergroup_{squad.slack_usergroup_id}"
        if cache_key not in _cache_usergroup_members:
            try:
                resp = await client.usergroups_users_list(
                    usergroup=squad.slack_usergroup_id
                )
                _cache_usergroup_members[cache_key] = resp["users"]
            except Exception:
                # usergroup 조회 실패 시 빈 리스트로 처리
                _cache_usergroup_members[cache_key] = []
        if user_id in _cache_usergroup_members[cache_key]:
            return squad
    return None


async def _build_tools(
    client: AsyncWebClient,
    user_id: str | None,
    thread: SlackThread,
    say,
) -> list:
    """질문자의 스쿼드에 맞춘 도구 목록을 만듭니다.

    작업 생성 도구는 스쿼드별 Notion DB를 대상으로 하며,
    후속 작업 도구는 프로젝트/구성요소 속성이 있는 메인 DB에서만 사용합니다.

    작업 리스트로 등록된 채널은 예외입니다. 작업이 노션이 아니라 그 채널의
    슬랙 리스트로 가므로 노션 작업 생성 도구와 후속 작업 도구가 리스트 도구로
    바뀝니다. 후속 작업은 노션 작업에 딸리는 개념이라 함께 빠집니다.
    노션 작업을 조회하고 고치는 도구는 그대로 둡니다.

    Args:
        client: 슬랙 클라이언트
        user_id: 질문자의 Slack 사용자 ID
        say: 메시지 전송 함수. Athena 결과 표를 스레드에 올릴 때 쓴다.

    Returns:
        list: 에이전트에 주입할 도구 목록
    """
    channel, thread_ts = thread.channel, thread.thread_ts
    slack_workspace = "monolith-keb2010"
    slack_thread_url = (
        f"https://{slack_workspace}.slack.com"
        f"/archives/{channel}/p{thread_ts.replace('.', '')}"
    )

    squad = await _get_user_squad(client, user_id)
    if squad and squad.notion_db and squad.notion_db.name != "main":
        task_ds_id = squad.notion_db.data_source_id
        title_prop = squad.notion_db.properties.title
        project_ds_id = None
    else:
        task_ds_id = DATA_SOURCE_ID
        title_prop = "제목"
        project_ds_id = PROJECT_DATA_SOURCE_ID

    # 작업 리스트로 등록된 채널은 작업을 노션이 아니라 그 리스트에 만든다.
    # 노션 작업 생성 도구를 같이 주면 에이전트가 둘 사이에서 흔들린다.
    #
    # 접속 실패는 노션 흐름으로 내려간다. 이 함수는 모든 답변이 지나는 길이라
    # 여기서 터지면 리스트와 무관한 기능까지 전부 무응답이 된다. 표가 없는
    # 경우(ProgrammingError)는 그대로 터뜨려 마이그레이션 누락을 드러낸다.
    try:
        task_list = await asyncio.to_thread(find_channel_task_list, channel)
        task_list_available = True
    except psycopg.OperationalError as error:
        print(f"작업 리스트 조회 실패, 노션으로 진행합니다: {error}")
        task_list = None
        task_list_available = False

    if task_list:
        create_tools = get_task_list_write_tools(
            client, channel, task_list, user_id, slack_thread_url
        )
    else:
        create_tools = [
            await asyncio.to_thread(
                get_create_notion_task_tool,
                user_id,
                slack_thread_url,
                task_ds_id,
                client,
                project_ds_id,
                title_prop,
            )
        ]
        if project_ds_id:
            create_tools.append(
                await asyncio.to_thread(
                    get_create_notion_follow_up_task_tool, task_ds_id
                )
            )
        # 조회가 실패한 동안에는 등록 도구를 주지 않는다. 이미 등록된 채널을
        # 미등록으로 보고 켜면 아무도 안 읽는 리스트가 하나 더 만들어진다.
        if task_list_available:
            create_tools += get_enable_task_list_tools(client, channel)

    notion_tools = [
        get_update_notion_task_deadline_tool(),
        await asyncio.to_thread(get_update_notion_task_status_tool, task_ds_id),
        get_notion_page_tool(),
    ]

    draft_sms = get_draft_sms_tool(client, channel, thread_ts)

    return (
        [search_tool, get_web_page_from_url]
        + create_tools
        + notion_tools
        + get_knowledge_channel_tools(client, channel)
        + get_knowledge_query_tools(client, user_id)
        + [draft_sms]
        + get_ops_mail_tools(client, thread)
        + get_hackathon_tools(client, channel, thread_ts, user_id)
        # 수백 행짜리 집계는 표를 컨텍스트에 실어 눈으로 세면 틀린다. 코드로 센다.
        # 차트는 슬랙에 올라가므로 클라이언트와 채널을 함께 넘긴다.
        + [
            get_execute_python_tool(
                thread_ts=thread_ts,
                slack_client=client,
                channel=channel,
                draft_sms=draft_sms.coroutine,
            )
        ]
        + [
            list_redash_dashboards,
            read_redash_dashboard,
            read_redash_query,
            get_execute_athena_query_tool(
                say=say, thread_ts=thread_ts, slack_client=client, channel=channel
            ),
        ]
    )


async def _answer_general(
    thread_ts: str,
    channel: str,
    user: str | None,
    text: str,
    say,
    client: AsyncWebClient,
    *,
    question_ts: str | None,
) -> None:
    thread = await read_thread(client, channel, thread_ts, question_ts)
    tools = await _build_tools(client, user, thread, say)
    await answer(thread, user, text, say, client, tools, ROBOT_INSTRUCTIONS)


def revise_request(feedback: str, previous: str, verbatim: bool) -> str:
    """[수정] 창에 적은 글을 에이전트에게 줄 질문으로 감쌉니다.

    창에는 고칠 점("더 짧게")을 적기도, 보낼 문장 자체를 적기도 합니다. 에이전트가
    글만 보고 가리면 섞인 글을 잘못 읽으므로, 적은 사람이 창에서 고른 것을 그대로
    알려 줍니다.

    앞 초안도 함께 넘깁니다. 카드는 수정 요청 문구로 바뀌고 에이전트는 스레드의
    글만 읽으므로, 넘기지 않으면 "나머지는 그대로" 둘 앞 초안을 모릅니다.

    Args:
        feedback: [수정] 창에 적은 글
        previous: 수정을 누른 초안의 내용
        verbatim: 적은 사람이 "보낼 문장을 적었다" 고 골랐으면 True

    Returns:
        str: 에이전트에게 줄 질문
    """
    if verbatim:
        how = (
            "적은 사람이 *보낼 문장을 적었다* 고 골랐습니다. 아래 글을 한 글자도 고치지"
            " 말고 그대로 메일 본문·문자 문안 전체로 써서 새 초안을 올리세요."
            " 인사·서명·이모지를 덧붙이거나 말투를 바꾸지 않습니다."
            " 받는 사람·제목·첨부·예약은 앞 초안 그대로 둡니다.\n"
        )
    else:
        how = (
            "적은 사람이 *고칠 점을 적었다* 고 골랐습니다. 아래 글을 본문에 그대로 옮기지"
            " 말고, 말한 부분만 고치고 나머지는 앞 초안 그대로 둔 새 초안을 올리세요.\n"
        )
    return (
        "[초안 수정 요청] 아래 초안의 [수정] 창에 이렇게 적었습니다.\n"
        f"{how}\n"
        f"[수정 창에 적은 글]\n{feedback}\n\n"
        f"[앞 초안]\n{previous}"
    )


def get_draft_revise(app):
    """문자·메일 초안 수정 피드백을 초안을 쓴 에이전트에게 되돌리는 콜백을 만듭니다.

    카드의 [수정] 은 모달로 피드백만 받습니다. 그 피드백을 스레드의 다음
    질문처럼 다시 태워야 에이전트가 앞의 대화(수신자·문안·의도)를 그대로 두고
    문안만 고쳐 새 초안을 올립니다.

    app/sms.py 가 아니라 여기서 만듭니다. 저쪽에서 이 모듈을 부르면
    general → sms → general 로 순환합니다.

    Args:
        app: slack_bolt AsyncApp

    Returns:
        `async (channel, thread_ts, user, text, previous, verbatim) -> None` 콜백
    """

    async def revise(
        channel: str,
        thread_ts: str,
        user: str,
        text: str,
        previous: str,
        verbatim: bool,
    ) -> None:
        async def say(payload, thread_ts=thread_ts):
            return await app.client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=payload.get("text", "초안을 다시 썼습니다"),
                **{k: v for k, v in payload.items() if k != "text"},
            )

        await _answer_general(
            thread_ts,
            channel,
            user,
            revise_request(text, previous, verbatim),
            say,
            app.client,
            question_ts=None,
        )

    return revise


SLACK_BUG_REPORT_CHANNEL_ID = "C07A5HVG6UR"
SLACK_DEV_ENV_INFRA_BUG_CHANNEL_ID = "C096HGFDFM1"

BUG_REPORT_CHANNEL_TO_PRODUCT = {
    SLACK_BUG_REPORT_CHANNEL_ID: "코들",
    SLACK_DEV_ENV_INFRA_BUG_CHANNEL_ID: None,
}


def register_general_handlers(app):
    """
    범용 봇의 이벤트 핸들러를 등록합니다.
    """

    @app.event("app_mention")
    async def app_mention(body, say):
        """
        슬랙에서 로봇을 멘션하여 대화를 시작하면 호출되는 이벤트
        """
        if is_duplicate_event(body):
            return

        event = body.get("event")

        if event is None:
            return

        # 봇이 보낸 메시지는 무시 (자기 자신을 태그하는 무한 루프 방지)
        if event.get("bot_id"):
            return

        thread_ts = event.get("thread_ts") or event["ts"]
        channel = event["channel"]
        user = event.get("user")
        text = event["text"]

        # OOM 분석 요청 감지 (특정 채널의 스레드에서 "분석" 키워드 멘션)
        # 예: "@봇 분석해줘", "@봇 이 알림 분석해주세요"
        if channel == "C07B6FT3R5L" and "분석" in text and event.get("thread_ts"):
            await analyze_oom.analyze_oom_alert(app.client, body, say)
            return

        await _answer_general(
            thread_ts, channel, user, text, say, app.client, question_ts=event["ts"]
        )

    @app.event("message")
    async def message(body, say):
        if is_duplicate_event(body):
            return

        event = body.get("event", {})
        channel = event.get("channel")

        if event.get("channel_type") == "im":
            # 봇 메시지와 편집·삭제 등 서브타입 이벤트는 무시
            if event.get("bot_id") or event.get("subtype"):
                return

            thread_ts = event.get("thread_ts") or event["ts"]
            user = event.get("user")
            await _answer_general(
                thread_ts,
                channel,
                user,
                event["text"],
                say,
                app.client,
                question_ts=event["ts"],
            )
        elif channel in BUG_REPORT_CHANNEL_TO_PRODUCT:
            if event.get("subtype") != "bot_message":
                return
            if event.get("thread_ts") in (None, event.get("ts")):
                await route_bug.route_bug(
                    app.client, body, BUG_REPORT_CHANNEL_TO_PRODUCT[channel]
                )

    app.command("/wa")(handle_wa)
