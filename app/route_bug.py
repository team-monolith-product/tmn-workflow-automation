"""
버그 신고 채널에 게시글이 올라오면,
그것을 다음과 같은 규칙을 바탕으로 담당자를 결정하여 멘션합니다.
- 신고가 올라온 채널의 제품을 담당하는 사람에게 할당
- 신고 내용과 관련한 직군 내에서 더 높은 우선 순위로 할당
- 출근을 한 사람을 더 높은 우선 순위로 할당
- 최근 버그 담당 수가 적은 사람에게 할당

이 파일은 직접 실행되지 않고, 모듈로 import 되어 사용됩니다.
슬랙 봇(app.py)이 이 파일을 import 하여 사용하길 기대합니다.
"""

import asyncio
from typing import Literal

from langchain.agents import create_agent
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field
from slack_sdk.web.async_client import AsyncWebClient

from service.bug_assignment import (
    INFRA_HISTORY,
    PRODUCT_HISTORY,
    assign_bug,
    select_candidate_emails,
)
from service.knowledge.query import (
    DEFAULT_CHAR_LIMIT,
    QUERY_TOOL_DESCRIPTION,
    run_query,
)
from service.llm import RESPONSES_OUTPUT_VERSION, SLACK_AGENT_MODEL
from service.slack import get_users_by_email_async
from service.teams import PRODUCT_USERGROUP_IDS, TEAM_USERGROUP_IDS
from service.worktime import get_working_emails

# query_log에서 사람이 친 검색과 구분하기 위한 표식
KNOWLEDGE_ACTOR = "bot:route_bug"

# 검색을 끝없이 반복하는 것을 막는 상한
KNOWLEDGE_RECURSION_LIMIT = 12


async def route_bug(
    slack_client: AsyncWebClient,
    body: dict,
    product: str | None,
) -> None:
    event = body["event"]
    if product is None:
        team, priority = "ie", "긴급"
    else:
        team, priority = await extract_team_and_priority_from_report_text(
            event.get("text", "")
        )

    working = await asyncio.to_thread(get_working_emails)
    users = await get_users_by_email_async(slack_client)
    emails = {user["id"]: email for email, user in users.items()}

    async def group_members(group_id: str) -> list[str]:
        response = await slack_client.usergroups_users_list(usergroup=group_id)
        return [emails[uid] for uid in response["users"] if uid in emails]

    teams = {
        name: await group_members(group) for name, group in TEAM_USERGROUP_IDS.items()
    }
    if product is None:
        history = INFRA_HISTORY
        candidates = teams[team]
        candidate_reason = f"{team}팀 담당 영역."
        listed = [("", email) for email in candidates]
    else:
        history = PRODUCT_HISTORY
        members = await group_members(PRODUCT_USERGROUP_IDS[product])
        candidates, candidate_reason = select_candidate_emails(
            team, product, teams, members
        )
        visible = set(members) | set(candidates)
        listed = [
            (f"[{name}]", email)
            for name, team_members in teams.items()
            for email in team_members
            if email in visible
        ]

    reason, assignee, counts = await assign_bug(
        history, candidates, candidate_reason, priority, working, teams
    )
    lines = [
        f"버그 신고가 접수되었습니다. 초기 담당자는 <@{users[assignee]['id']}>입니다.",
        f"선택 사유: {reason}\n",
        "만약 이 담당자가 적절하지 않다면, 아래 정보에 기반하여 적절히 담당자를 선택해주세요.",
    ]
    lines.extend(
        f"- {label}{users[email].get('real_name') or users[email]['id']} 출근({'✅' if email in working else '❌'}) / 최근 {counts[email]}회"
        for label, email in listed
    )
    await slack_client.chat_postMessage(
        channel=event["channel"], text="\n".join(lines), thread_ts=event["ts"]
    )


class TeamAndPriority(BaseModel):
    """버그 신고에서 뽑아낸 담당 직군과 우선순위"""

    team: Literal["ie", "fe", "be"] = Field(description="버그와 관련된 직군 식별자")
    priority: Literal["보통", "높음", "긴급"] = Field(description="버그의 우선순위")


EXTRACT_SYSTEM_PROMPT = """
당신은 버그 신고 내용을 분석하여 관련 직군과 우선순위를 결정하는 전문가입니다.

판단하기 전에 query_knowledge 로 사내 과거 대화를 찾아보세요.
신고에 등장하는 기능 이름, 화면 이름, 식별자를 핵심 단어로 넣습니다.
증상만 보면 화면 문제로 보이지만 실제로는 서버 문제인 신고가 잦아서,
같은 증상을 누가 어느 채널에서 다뤘는지가 신고 본문보다 나은 근거입니다.
개발 채널은 직군으로 나뉘어 있습니다. t_개발_프론트는 fe, t_개발_백은 be,
t_개발_인프라는 ie 입니다. data_source.name 이 채널 이름이므로, 어느 채널에서
다뤘는지는 채널별로 세어 보면 됩니다.

직군 분류:
- fe: 프론트엔드 관련 버그 (UI, 사용자 상호작용, 브라우저 렌더링 등)
- be: 백엔드 관련 버그 (API, 데이터베이스, 서버 로직 등)
- ie: 인프라 관련 버그 (배포, 서버 환경, 네트워크, 성능 등)

우선순위 분류:
- 신고 본문에 아래 분류가 직접 포함된다면 그 분류를 추출하세요. 그렇지 않다면 다음 기준을 사용하여 판단하세요.
- 긴급: 수 시간 내에 즉시 해결이 필요한 경우
- 높음: 며칠 내에 해결이 필요한 경우
- 보통: 버그가 과거에도 존재한 것으로 추정되며 해결이 시급하지 않은 경우
"""


@tool(description=QUERY_TOOL_DESCRIPTION)
async def query_knowledge(sql: str, char_limit: int = DEFAULT_CHAR_LIMIT) -> str:
    # psycopg는 동기라 스레드에서 실행합니다.
    return await asyncio.to_thread(
        run_query, sql, KNOWLEDGE_ACTOR, "route_bug", char_limit
    )


async def extract_team_and_priority_from_report_text(
    text: str,
) -> tuple[Literal["ie", "fe", "be"], Literal["보통", "높음", "긴급"]]:
    """버그 신고 메시지 내용을 분석하여 관련 직군/우선순위 반환"""
    agent = create_agent(
        ChatOpenAI(model=SLACK_AGENT_MODEL, output_version=RESPONSES_OUTPUT_VERSION),
        [query_knowledge],
        system_prompt=EXTRACT_SYSTEM_PROMPT,
        response_format=TeamAndPriority,
    )
    response = await agent.ainvoke(
        {"messages": [{"role": "user", "content": text}]},
        {"recursion_limit": KNOWLEDGE_RECURSION_LIMIT},
    )

    team_and_priority: TeamAndPriority = response["structured_response"]
    return team_and_priority.team, team_and_priority.priority
