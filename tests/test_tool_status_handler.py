import asyncio
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from slack_bolt.context.say.async_say import AsyncSay
from slack_sdk.web.async_client import AsyncWebClient

from app.tool_status_handler import ToolStatusHandler


@pytest.fixture
async def progress():
    writes = []

    async def receive(request):
        payload = await request.json()
        writes.append((request.path, payload))
        return web.json_response({"ok": True, "ts": "123.456"})

    app = web.Application()
    app.router.add_post("/chat.postMessage", receive)
    app.router.add_post("/chat.update", receive)
    async with TestServer(app) as server:
        client = AsyncWebClient(token="xoxb-test", base_url=str(server.make_url("/")))
        yield ToolStatusHandler(AsyncSay(client, "C1"), "123.000", client, "C1"), writes

    assert writes[0][0] == "/chat.postMessage"
    assert writes[0][1]["thread_ts"] == "123.000"
    for path, update in writes[1:]:
        assert path == "/chat.update"
        assert update["ts"] == "123.456"
    for _, payload in writes:
        assert payload["channel"] == "C1"
        assert payload["text"]
        assert 1 <= len(payload["blocks"][0]["text"]["text"]) <= 3000


async def test_parallel_calls_finish_in_the_same_message(progress):
    handler, writes = progress
    first, second = uuid4(), uuid4()
    await asyncio.gather(
        handler.on_tool_start({"name": "search"}, "<@U1>", run_id=first),
        handler.on_tool_start({"name": "query"}, "{}", run_id=second),
    )
    await asyncio.gather(
        handler.on_tool_error(RuntimeError(), run_id=second),
        handler.on_tool_end("done", run_id=first),
    )
    final = writes[-1][1]["blocks"][0]["text"]["text"]
    assert "✅ search(&lt;@U1&gt;)" in final
    assert "❌ query({})" in final
    assert "⏳" not in final


async def test_long_parallel_history_coalesces_updates(progress, monkeypatch):
    handler, writes = progress
    monkeypatch.setenv("LANGSMITH_ORG_ID", str(uuid4()))
    monkeypatch.setenv("LANGSMITH_PROJECT_ID", str(uuid4()))
    root = uuid4()
    await handler.on_chain_start({}, {}, run_id=root)
    ids = [uuid4() for _ in range(200)]
    await asyncio.gather(
        *(
            handler.on_tool_start({"name": f"read_{i}"}, "긴 검색어" * 30, run_id=run)
            for i, run in enumerate(ids)
        )
    )
    running = writes[-1][1]["blocks"][0]["text"]["text"]
    assert "⏳ 실행 중 200개" in running
    assert "⏳ read_199(" in running
    assert f"trace_id={root}|LangSmith Trace>" in running

    await asyncio.gather(*(handler.on_tool_end("done", run_id=run) for run in ids))
    final = writes[-1][1]["blocks"][0]["text"]["text"]
    assert "✅ 완료 200개" in final
    assert "이전 호출 상세 생략" in final
    assert len(writes) <= 4
