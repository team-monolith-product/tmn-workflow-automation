"""
팀모노리스 로봇이 쓰는 도구를 모읍니다.

슬랙 로봇(app/general.py), 예약 작업의 회차, MCP(app/robot_mcp.py)가 모두 여기서
도구를 받습니다. 도구 목록이 슬랙 이벤트 핸들러에 묶여 있으면 MCP 서버가 핸들러
모듈 전체를 끌어오게 되므로 따로 둡니다.
"""

import asyncio

import psycopg
from cachetools import TTLCache
from slack_sdk.web.async_client import AsyncWebClient

from .common import (
    search_tool,
    get_web_page_from_url,
    get_create_notion_task_tool,
    get_update_notion_task_deadline_tool,
    get_update_notion_task_status_tool,
    get_create_notion_follow_up_task_tool,
)
from .hackathon_inquiry import get_hackathon_tools
from .knowledge import get_knowledge_channel_tools, get_knowledge_query_tools
from .ops_mail import get_ops_mail_tools
from .scheduled_task import get_scheduled_task_tools
from .sms import get_draft_sms_tool
from .task_list import get_enable_task_list_tools, get_task_list_write_tools
from .tools.data_tools import (
    DATA_GUIDE,
    SLACK_DATA_GUIDE,
    get_execution_tools,
    get_redash_tools,
)
from .tools.notion_page_tools import get_notion_page_tools
from .tools.slack_place import SlackPlace
from .tools.slack_tools import (
    get_list_members_tool,
    get_message_reactions_tool,
    get_post_channel_message_tool,
)
from service.config import load_config, Squad
from service.slack_task_list import find_channel_task_list

# 상수들
# Notion API 2025-09-03 버전부터 data_source_id를 직접 사용
DATA_SOURCE_ID: str = "3e050c5a-11f3-4a3e-b6d0-498fe06c9d7b"  # 작업 DB (기본값)
PROJECT_DATA_SOURCE_ID: str = "1023943f-84d1-4223-a5a6-0c26e22d09f0"  # 프로젝트 DB

# 데이터 분석 지침은 도구와 함께 app/tools/data_tools.py 에 있다.
ROBOT_INSTRUCTIONS: str = DATA_GUIDE + SLACK_DATA_GUIDE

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


async def build_robot_tools(
    client: AsyncWebClient,
    user_id: str | None,
    channel: str,
    thread_ts: str,
) -> list:
    """슬랙 로봇이 쓰는 도구 전부입니다.

    스레드와 상관없이 똑같은 도구에 그 스레드에 묶인 도구(build_thread_tools)를
    더합니다. MCP 는 앞의 것을 클라이언트에 직접 등록하거나(노션 페이지·Redash)
    클라이언트가 이미 가지고 있어(웹·지식 질의) 뒤의 것만 부릅니다.

    Args:
        client: 슬랙 클라이언트
        user_id: 질문자의 Slack 사용자 ID
        channel: 채널 ID
        thread_ts: 스레드 타임스탬프

    Returns:
        list: 에이전트에 주입할 도구 목록
    """
    return (
        [search_tool, get_web_page_from_url]
        + get_notion_page_tools()
        + get_redash_tools()
        + get_knowledge_query_tools(client, user_id)
        + await build_thread_tools(client, user_id, channel, thread_ts)
    )


async def build_thread_tools(
    client: AsyncWebClient,
    user_id: str | None,
    channel: str,
    thread_ts: str,
) -> list:
    """그 스레드와 질문자에 묶인 도구를 만듭니다.

    결과가 스레드에 올라가거나(초안 카드·Athena 표·차트), 채널과 질문자의
    스쿼드에 따라 도구 구성이 달라지는 도구입니다.

    작업 생성 도구는 스쿼드별 Notion DB를 대상으로 하며,
    후속 작업 도구는 프로젝트/구성요소 속성이 있는 메인 DB에서만 사용합니다.

    작업 리스트로 등록된 채널은 예외입니다. 작업이 노션이 아니라 그 채널의
    슬랙 리스트로 가므로 노션 작업 생성 도구와 후속 작업 도구가 리스트 도구로
    바뀝니다. 후속 작업은 노션 작업에 딸리는 개념이라 함께 빠집니다.
    노션 작업을 조회하고 고치는 도구는 그대로 둡니다.

    Args:
        client: 슬랙 클라이언트
        user_id: 질문자의 Slack 사용자 ID
        channel: 채널 ID
        thread_ts: 스레드 타임스탬프

    Returns:
        list: 에이전트에 주입할 도구 목록
    """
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
            get_create_notion_task_tool(
                user_id,
                slack_thread_url,
                task_ds_id,
                client,
                project_ds_id,
                title_prop,
            )
        ]
        if project_ds_id:
            create_tools.append(get_create_notion_follow_up_task_tool(task_ds_id))
        # 조회가 실패한 동안에는 등록 도구를 주지 않는다. 이미 등록된 채널을
        # 미등록으로 보고 켜면 아무도 안 읽는 리스트가 하나 더 만들어진다.
        if task_list_available:
            create_tools += get_enable_task_list_tools(client, channel)

    draft_sms = get_draft_sms_tool(client, channel, thread_ts)

    return (
        create_tools
        + [
            get_update_notion_task_deadline_tool(),
            get_update_notion_task_status_tool(task_ds_id),
        ]
        + get_knowledge_channel_tools(client, channel)
        + [draft_sms]
        + get_ops_mail_tools(client, channel, thread_ts)
        + get_scheduled_task_tools(channel, thread_ts, user_id)
        + get_hackathon_tools(client, channel, thread_ts, user_id)
        + [
            get_post_channel_message_tool(client, channel),
            get_list_members_tool(client),
            get_message_reactions_tool(client, channel, thread_ts),
        ]
        # 데이터 봇·MCP 와 같은 데이터 분석 도구. 사용 지침은 ROBOT_INSTRUCTIONS 에 있다.
        # 수백 행짜리 집계는 표를 컨텍스트에 실어 눈으로 세면 틀린다. 코드로 센다.
        + get_execution_tools(
            SlackPlace(client, channel, thread_ts),
            draft_sms=draft_sms.coroutine,
        )
    )
