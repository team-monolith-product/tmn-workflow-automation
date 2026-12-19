"""버그 신고 담당자 선정 로직 테스트"""

import json
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from app import route_bug
from app.route_bug import (
    KNOWLEDGE_ACTOR,
    extract_team_and_priority_from_report_text,
)
from service import bug_assignment, slack
from service.bug_assignment import select_assignee_email, select_candidate_emails
from service.teams import PRODUCT_USERGROUP_IDS, TEAM_USERGROUP_IDS

TEAM_TO_EMAILS = {
    "fe": ["shc@team-mono.com", "kbc@team-mono.com"],
    "be": ["ksy@team-mono.com", "peko@team-mono.com"],
    "ie": ["byb@team-mono.com", "rhs@team-mono.com", "pky@team-mono.com"],
}

CODLE_EMAILS = [
    "shc@team-mono.com",
    "kbc@team-mono.com",
    "peko@team-mono.com",
    "yjlee@team-mono.com",
]


async def test_classify_after_knowledge_search(monkeypatch):
    sql = "SELECT url FROM item WHERE lower(raw_text) LIKE '%배부순서%'"
    queries = []
    requests = []

    def query(statement, actor, source, limit):
        queries.append((statement, actor, source))
        return "server-result"

    async def respond(request):
        body = await request.json()
        requests.append(body)
        if len(requests) == 1:
            output = {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "query_knowledge",
                "arguments": json.dumps({"sql": sql}),
            }
        else:
            output = {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "annotations": [],
                        "text": json.dumps({"team": "be", "priority": "높음"}),
                    }
                ],
            }
        return web.json_response(
            {
                "id": f"resp_{len(requests)}",
                "object": "response",
                "status": "completed",
                "model": body["model"],
                "created_at": 1,
                "output": [output],
            }
        )

    app = web.Application()
    app.router.add_post("/v1/responses", respond)
    monkeypatch.setattr(route_bug, "run_query", query)
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    async with TestServer(app) as server:
        monkeypatch.setenv("OPENAI_BASE_URL", str(server.make_url("/v1")))
        result = await extract_team_and_priority_from_report_text("배부순서 오류")

    first, second = requests
    assert "query_knowledge" in {tool["name"] for tool in first["tools"]}
    assert first["input"][0]["content"] == route_bug.EXTRACT_SYSTEM_PROMPT
    assert first["input"][-1]["content"] == "배부순서 오류"
    assert queries == [(sql, KNOWLEDGE_ACTOR, "route_bug")]
    assert second["input"][-1]["output"] == "server-result"
    assert result == ("be", "높음")


class TestSelectCandidateEmails:
    def test_narrows_to_product_and_team(self):
        """제품과 직군의 교집합으로 후보를 좁힌다"""
        candidate_emails, reason = select_candidate_emails(
            "be", "코들", TEAM_TO_EMAILS, CODLE_EMAILS
        )

        assert candidate_emails == ["peko@team-mono.com"]
        assert reason == "코들 담당 be팀 영역."

    def test_excludes_product_member_without_team(self):
        """제품팀이라도 직군 그룹에 없는 인원은 후보가 아니다"""
        candidate_emails, _ = select_candidate_emails(
            "fe", "코들", TEAM_TO_EMAILS, CODLE_EMAILS
        )

        assert "yjlee@team-mono.com" not in candidate_emails
        assert candidate_emails == ["shc@team-mono.com", "kbc@team-mono.com"]

    def test_falls_back_to_whole_team_when_product_has_none(self):
        """제품팀에 해당 직군 인원이 없으면 직군 전체로 넓힌다"""
        candidate_emails, reason = select_candidate_emails(
            "ie", "코들", TEAM_TO_EMAILS, CODLE_EMAILS
        )

        assert candidate_emails == TEAM_TO_EMAILS["ie"]
        assert "코들팀에 ie 인원이 없어" in reason


class TestSelectAssigneeEmail:
    def test_picks_least_assigned(self):
        """후보 중 최근 담당 건수가 가장 적은 사람을 뽑는다"""
        _, assignee_email = select_assignee_email(
            TEAM_TO_EMAILS["fe"],
            "코들 담당 fe팀 영역.",
            "보통",
            working_emails=[],
            team_to_emails=TEAM_TO_EMAILS,
            email_to_bug_count={"shc@team-mono.com": 3, "kbc@team-mono.com": 1},
        )

        assert assignee_email == "kbc@team-mono.com"

    def test_ignores_working_state_when_not_urgent(self):
        """긴급이 아니면 출근 여부와 무관하게 후보를 유지한다"""
        reason_text, assignee_email = select_assignee_email(
            ["peko@team-mono.com"],
            "코들 담당 be팀 영역.",
            "보통",
            working_emails=["ksy@team-mono.com"],
            team_to_emails=TEAM_TO_EMAILS,
            email_to_bug_count={},
        )

        assert assignee_email == "peko@team-mono.com"
        assert "긴급 아니므로" in reason_text

    def test_prefers_working_candidate_when_urgent(self):
        """긴급이면 후보 중 출근한 사람을 우선한다"""
        _, assignee_email = select_assignee_email(
            TEAM_TO_EMAILS["fe"],
            "코들 담당 fe팀 영역.",
            "긴급",
            working_emails=["kbc@team-mono.com"],
            team_to_emails=TEAM_TO_EMAILS,
            email_to_bug_count={"kbc@team-mono.com": 5},
        )

        assert assignee_email == "kbc@team-mono.com"

    def test_widens_to_other_teams_when_no_candidate_works(self):
        """긴급인데 후보가 모두 결근이면 다른 팀 출근자로 넓힌다"""
        _, assignee_email = select_assignee_email(
            TEAM_TO_EMAILS["fe"],
            "코들 담당 fe팀 영역.",
            "긴급",
            working_emails=["byb@team-mono.com"],
            team_to_emails=TEAM_TO_EMAILS,
            email_to_bug_count={},
        )

        assert assignee_email == "byb@team-mono.com"

    def test_falls_back_to_cto_when_no_candidate(self):
        """후보가 아예 없으면 CTO가 받는다"""
        _, assignee_email = select_assignee_email(
            [],
            "코들 담당 be팀 영역.",
            "보통",
            working_emails=[],
            team_to_emails=TEAM_TO_EMAILS,
            email_to_bug_count={},
        )

        assert assignee_email == "lch@team-mono.com"


@pytest.mark.parametrize(
    ("product", "prefix", "assignee"),
    [
        ("코들", "workflow_automation/bug_assigment_time_list", "fe"),
        (None, "workflow_automation/dev_env_infra_bug_assigment_time_list", "ie"),
    ],
)
async def test_routes_report_without_blocking_or_mixing_history(
    monkeypatch, product, prefix, assignee
):
    loop_thread = threading.get_ident()

    def working():
        assert threading.get_ident() != loop_thread
        return ["ie@example.com"]

    classify = AsyncMock(return_value=("fe", "보통"))
    monkeypatch.setattr(route_bug, "get_working_emails", working)
    monkeypatch.setattr(
        route_bug, "extract_team_and_priority_from_report_text", classify
    )
    monkeypatch.setattr(slack, "_cache_slack_users", {})
    client = AsyncMock()
    client.users_list.return_value = {
        "members": [
            {"id": name, "real_name": name, "profile": {"email": f"{name}@example.com"}}
            for name in ("fe", "ie")
        ]
    }
    groups = {
        TEAM_USERGROUP_IDS["fe"]: ["fe"],
        TEAM_USERGROUP_IDS["ie"]: ["ie"],
        PRODUCT_USERGROUP_IDS["코들"]: ["fe"],
    }
    client.usergroups_users_list.side_effect = lambda usergroup: {
        "users": groups.get(usergroup, [])
    }

    now = 10 * bug_assignment.WEEK
    monkeypatch.setattr(bug_assignment, "time", MagicMock(time=lambda: now))
    pipe = MagicMock()
    pipe.mget = AsyncMock(
        return_value=[json.dumps([0, now - bug_assignment.WEEK, now - 1])] * 2
    )

    async def transaction(callback, *keys, value_from_callable):
        assert value_from_callable
        assert set(keys) == {f"{prefix}/fe@example.com", f"{prefix}/ie@example.com"}
        return await callback(pipe)

    with patch.object(bug_assignment.Redis, "from_url") as connect:
        connect.return_value.__aenter__.return_value.transaction = transaction
        await route_bug.route_bug(
            client, {"event": {"channel": "C1", "text": "신고", "ts": "42"}}, product
        )

    if product is None:
        classify.assert_not_awaited()
        assert client.usergroups_users_list.await_count == 3
    else:
        classify.assert_awaited_once_with("신고")
    pipe.mget.assert_awaited_once()
    pipe.multi.assert_called_once()
    pipe.set.assert_called_once_with(
        f"{prefix}/{assignee}@example.com",
        json.dumps([now - bug_assignment.WEEK, now - 1, now]),
        ex=4 * bug_assignment.WEEK,
    )
    client.users_info.assert_not_awaited()
    client.chat_postMessage.assert_awaited_once()
    reply = client.chat_postMessage.await_args.kwargs
    assert reply["channel"] == "C1"
    assert reply["thread_ts"] == "42"
    assert f"<@{assignee}>" in reply["text"]
    assert "최근 1회" in reply["text"]
