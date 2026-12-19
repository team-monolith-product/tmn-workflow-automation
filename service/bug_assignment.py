import json
import os
import random
import time
from typing import Literal

from redis.asyncio import Redis
from redis.asyncio.client import Pipeline

PRODUCT_HISTORY = "workflow_automation/bug_assigment_time_list"
INFRA_HISTORY = "workflow_automation/dev_env_infra_bug_assigment_time_list"
WEEK = 7 * 24 * 60 * 60
FALLBACK_EMAIL = "lch@team-mono.com"


def select_candidate_emails(
    team: Literal["ie", "fe", "be"],
    product: str,
    team_to_emails: dict[Literal["ie", "fe", "be"], list[str]],
    product_emails: list[str],
) -> tuple[list[str], str]:
    """제품과 직군의 교집합으로 담당자 후보군을 좁힙니다.

    제품팀에 해당 직군 인원이 아무도 없으면(예: 코들팀의 인프라) 직군 전체로 넓힙니다.
    제품팀 전체로 넓히면 인프라 신고를 프론트·백엔드 인원에게 주게 되기 때문입니다.

    Args:
        team: 신고 내용과 관련한 직군
        product: 신고가 올라온 채널의 제품
        team_to_emails: 직군별 구성원 이메일 목록
        product_emails: 제품 담당 구성원 이메일 목록

    Returns:
        tuple[list[str], str]: 후보 이메일 목록과 선택 사유
    """
    team_emails: list[str] = team_to_emails.get(team, [])
    product_team_emails: list[str] = [
        email for email in team_emails if email in product_emails
    ]

    if product_team_emails:
        return product_team_emails, f"{product} 담당 {team}팀 영역."

    return (
        team_emails,
        f"{product} 담당 {team}팀 영역. {product}팀에 {team} 인원이 없어 {team}팀 전체 선택.",
    )


def select_assignee_email(
    candidate_emails: list[str],
    candidate_reason: str,
    priority: Literal["보통", "높음", "긴급"],
    working_emails: list[str],
    team_to_emails: dict[Literal["ie", "fe", "be"], list[str]],
    email_to_bug_count: dict[str, int],
) -> tuple[str, str]:
    reasons = [candidate_reason, f"우선순위 {priority}."]
    if priority == "긴급":
        reasons.append("긴급이므로 업무 여부 고려.")
        working = set(working_emails)
        on_duty = [email for email in candidate_emails if email in working]
        if on_duty:
            candidate_emails = on_duty
            reasons.append("후보 중 업무 중 인원 선택.")
        else:
            others = [
                email
                for team in team_to_emails.values()
                for email in team
                if email in working
            ]
            if others:
                candidate_emails = others
                reasons.append("후보 중 업무 중 인원 없음. 다른 팀 업무 중 인원 선택.")
            else:
                reasons.append("개발팀 전체 업무 중 인원 없음. 후보 전체 유지.")
    else:
        reasons.append("긴급 아니므로 업무 여부 상관 없음. 후보 전체 유지.")

    if not candidate_emails:
        return "예외 상황.", FALLBACK_EMAIL

    minimum = min(email_to_bug_count.get(email, 0) for email in candidate_emails)
    least_assigned = [
        email
        for email in candidate_emails
        if email_to_bug_count.get(email, 0) == minimum
    ]
    reasons.append(
        f"버그 할당 건수가 최소({minimum})인 인원 {len(least_assigned)}명 중 무작위 추첨."
    )
    return " ".join(reasons), random.choice(least_assigned)


async def assign_bug(
    history: str,
    candidate_emails: list[str],
    candidate_reason: str,
    priority: Literal["보통", "높음", "긴급"],
    working_emails: list[str],
    team_to_emails: dict[Literal["ie", "fe", "be"], list[str]],
) -> tuple[str, str, dict[str, int]]:
    emails = {email for team in team_to_emails.values() for email in team}
    if not candidate_emails:
        emails.add(FALLBACK_EMAIL)
    keys = {email: f"{history}/{email}" for email in emails}

    async def select_and_record(pipe: Pipeline) -> tuple[str, str, dict[str, int]]:
        values = await pipe.mget(list(keys.values()))
        now = time.time()
        timestamps = {
            email: json.loads(value) if value else []
            for email, value in zip(keys, values, strict=True)
        }
        counts = {
            email: sum(t > now - WEEK for t in times)
            for email, times in timestamps.items()
        }
        reason, assignee = select_assignee_email(
            candidate_emails,
            candidate_reason,
            priority,
            working_emails,
            team_to_emails,
            counts,
        )
        recent = [t for t in timestamps[assignee] if t > now - 2 * WEEK]
        recent.append(now)
        pipe.multi()
        pipe.set(keys[assignee], json.dumps(recent), ex=4 * WEEK)
        return reason, assignee, counts

    async with Redis.from_url(
        os.environ.get("REDIS_URL", "redis://localhost:6379"),
        password=os.environ.get("REDIS_PASSWORD", ""),
        decode_responses=True,
    ) as client:
        return await client.transaction(
            select_and_record, *keys.values(), value_from_callable=True
        )
