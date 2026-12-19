import unicodedata

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from slack_sdk.web.async_client import AsyncWebClient

from app import common, ops_mail
from ops_mail_fakes import CHANNEL, FakeSlack, fake_db
from service import slack


def upload(name, version):
    return {"name": name, "url_private_download": f"https://files.slack.com/{version}"}


@pytest.fixture
async def ask(monkeypatch):
    monkeypatch.setattr(slack, "_cache_slack_users", {})
    prompts = []
    chunks = []

    class Model(FakeMessagesListChatModel):
        def _generate(self, messages, *args, **kwargs):
            prompts.append([message.content for message in messages])
            return super()._generate(messages, *args, **kwargs)

    async def say(payload, thread_ts):
        assert thread_ts == "1.0"
        (section,) = payload["blocks"]
        assert section["type"] == "section"
        assert section["text"]["type"] == "mrkdwn"
        chunks.append(section["text"]["text"])

    async def run(thread, response, instructions=""):
        model = Model(responses=[AIMessage(content=response)])
        monkeypatch.setattr(common, "ChatOpenAI", lambda **kwargs: model)
        await common.answer(thread, "U1", "보내줘", say, client, [], instructions)
        return prompts.pop(), chunks

    async def users(request):
        return web.json_response(
            {"ok": True, "members": [{"id": "U1", "real_name": "영빈"}]}
        )

    async def replies(request):
        if not request.query.get("cursor"):
            return web.json_response(
                {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1.0",
                            "text": "자료",
                            "files": [upload("이전.pdf", 1), {"id": "deleted"}],
                        }
                    ],
                    "response_metadata": {"next_cursor": "page2"},
                }
            )
        assert request.query["cursor"] == "page2"
        assert request.query["latest"] == "2.0"
        return web.json_response(
            {
                "ok": True,
                "messages": [
                    {
                        "ts": "2.0",
                        "text": "보내줘",
                        "user": "U1",
                        "files": [
                            upload(unicodedata.normalize("NFD", "계획.pdf"), 2),
                            {**upload("외부.pdf", 2), "is_external": True},
                        ],
                    },
                    {
                        "ts": "3.0",
                        "text": "추가",
                        "user": "U1",
                        "files": [upload("계획.pdf", 3)],
                    },
                ],
            }
        )

    api = web.Application()
    api.router.add_get("/conversations.replies", replies)
    api.router.add_route("*", "/users.list", users)
    async with TestServer(api) as server:
        client = AsyncWebClient(token="xoxb-test", base_url=str(server.make_url("/")))
        yield client, run


async def test_answer_and_draft_use_the_same_files_at_question_time(ask, monkeypatch):
    client, run = ask
    thread = await slack.read_thread(client, CHANNEL, "1.0", "2.0")
    (system, prompt), chunks = await run(
        thread,
        [
            {"type": "text", "text": "부산"},
            {"type": "reasoning", "summary": []},
            {"type": "text", "text": " 연수"},
        ],
        "\n데이터 지침",
    )
    assert system.endswith("\n데이터 지침")
    assert "Bot:\n자료\n[첨부 파일: 이전.pdf]" in prompt
    assert prompt.count("보내줘") == 1
    assert "영빈" in prompt
    assert prompt.endswith("보내줘\n[첨부 파일: 계획.pdf]\n")
    assert "추가" not in prompt
    assert "외부.pdf" not in prompt
    assert chunks == ["부산 연수"]

    monkeypatch.setenv("OPS_MAIL_SLACK_CHANNEL_ID", CHANNEL)
    fake_db(monkeypatch, ops_mail, thread=None)
    monkeypatch.setattr(ops_mail, "_DRAFTS", {})
    (tool,) = ops_mail.get_ops_mail_tools(FakeSlack(), thread)
    await tool.ainvoke(
        {
            "body": "안내",
            "to": ["a@b.kr"],
            "subject": "안내",
            "attachments": ["계획.pdf"],
        }
    )
    (draft,) = ops_mail._DRAFTS.values()
    (file,) = draft.attachments
    assert (file.name, file.url) == ("계획.pdf", "https://files.slack.com/2")


async def test_revision_keeps_last_message_and_splits_answer(ask):
    _, run = ask
    last = {
        "ts": "1.0",
        "user": "U1",
        "text": "참고용",
        "files": [upload("참고.xlsx", 1)],
    }
    text = "가" * 3000 + "나" * 3000 + "다"
    (_, prompt), chunks = await run(
        slack.SlackThread(CHANNEL, "1.0", None, [last]), text
    )
    assert "참고용\n[첨부 파일: 참고.xlsx]" in prompt
    assert prompt.endswith("보내줘\n")
    assert chunks == [text[:3000], text[3000:6000], "다"]


async def test_no_history_or_visible_response(ask):
    _, run = ask
    _, chunks = await run(
        slack.SlackThread(CHANNEL, "1.0", "1.0", []),
        [{"type": "reasoning", "summary": []}],
    )
    assert chunks == ["(응답할 내용이 없습니다.)"]
