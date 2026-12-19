"""
콘텐츠 비서 봇 전용 로직
"""

import asyncio

from service.slack import read_thread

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

# 콘텐츠 팀 전용 노션 데이터베이스 ID
# Notion API 2025-09-03 버전부터 data_source_id를 직접 사용
CONTENTS_DATA_SOURCE_ID: str = "fecd7fca-8280-4f02-b78f-7fa720f53aa6"  # 작업 로드맵 DB
CONTENTS_PROJECT_DATA_SOURCE_ID: str = (
    "d8d7d2cd-0c62-4314-a2b7-754ad345c0ee"  # 콘텐츠 프로젝트 DB
)


def register_contents_handlers(app_contents):
    """
    콘텐츠 봇의 이벤트 핸들러를 등록합니다.
    """

    @app_contents.event("app_mention")
    async def app_mention_contents(body, say):
        """
        슬랙에서 콘텐츠 비서를 멘션하여 대화를 시작하면 호출되는 이벤트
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

        # Slack 스레드 링크 만들기
        slack_workspace = "monolith-keb2010"
        thread_ts_for_link = thread_ts.replace(".", "")
        slack_thread_url = (
            f"https://{slack_workspace}.slack.com"
            f"/archives/{channel}/p{thread_ts_for_link}"
        )

        notion_tools = [
            await asyncio.to_thread(
                get_create_notion_task_tool,
                user,
                slack_thread_url,
                CONTENTS_DATA_SOURCE_ID,
                app_contents.client,
                CONTENTS_PROJECT_DATA_SOURCE_ID,
            ),
            get_update_notion_task_deadline_tool(),
            await asyncio.to_thread(
                get_update_notion_task_status_tool, CONTENTS_DATA_SOURCE_ID
            ),
            await asyncio.to_thread(
                get_create_notion_follow_up_task_tool, CONTENTS_DATA_SOURCE_ID
            ),
            get_notion_page_tool(),
        ]
        tools = [search_tool, get_web_page_from_url] + notion_tools
        thread = await read_thread(app_contents.client, channel, thread_ts, event["ts"])
        await answer(thread, user, text, say, app_contents.client, tools)
