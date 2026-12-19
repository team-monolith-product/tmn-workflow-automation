"""
툴 호출 상태를 슬랙에 표시하는 콜백 핸들러
"""

import asyncio
import os
from dataclasses import dataclass
from uuid import UUID

from langchain_core.callbacks import AsyncCallbackHandler

from service.slack import escape

RUNNING = "⏳"
COMPLETED = "✅"
FAILED = "❌"


@dataclass
class _Call:
    detail: str
    status: str = RUNNING


class ToolStatusHandler(AsyncCallbackHandler):
    def __init__(self, say, thread_ts: str, slack_client, channel: str):
        self.say = say
        self.thread_ts = thread_ts
        self.slack_client = slack_client
        self.channel = channel
        self._message_ts: str | None = None
        self._calls: dict[UUID, _Call] = {}
        self._lock = asyncio.Lock()
        self._trace = ""
        self._sent = ""
        self._version = 0

    async def on_chain_start(
        self, serialized, inputs, *, run_id: UUID, parent_run_id=None, **kwargs
    ) -> None:
        if parent_run_id is not None or self._trace:
            return
        org = os.getenv("LANGSMITH_ORG_ID")
        project = os.getenv("LANGSMITH_PROJECT_ID")
        if org and project:
            url = f"https://smith.langchain.com/o/{org}/projects/p/{project}/r/{run_id}?trace_id={run_id}"
            self._trace = f"🔍 <{url}|LangSmith Trace>\n\n"
        else:
            self._trace = f"🔍 LangSmith Run ID: `{run_id}`\n\n"

    async def on_tool_start(
        self, serialized, input_str: str, *, run_id: UUID, **kwargs
    ) -> None:
        params = input_str[:50] + "..." if len(input_str) > 50 else input_str
        self._calls[run_id] = _Call(f"{serialized['name']}({escape(params)})")
        await self._publish()

    async def on_tool_end(self, output, *, run_id: UUID, **kwargs) -> None:
        await self._finish(run_id, COMPLETED)

    async def on_tool_error(self, error, *, run_id: UUID, **kwargs) -> None:
        await self._finish(run_id, FAILED)

    async def _finish(self, run_id: UUID, status: str) -> None:
        if call := self._calls.get(run_id):
            call.status = status
            await self._publish()

    def _format_status(self) -> tuple[str, str]:
        groups = {COMPLETED: [], FAILED: [], RUNNING: []}
        for call in self._calls.values():
            groups[call.status].append(f"{call.status} {call.detail}")

        summary = (
            f"✅ 완료 {len(groups[COMPLETED])}개 · ❌ 오류 {len(groups[FAILED])}개 · "
            f"⏳ 실행 중 {len(groups[RUNNING])}개"
        )
        text = self._trace + "\n".join(
            line for lines in groups.values() for line in lines
        )
        if len(text) <= 3000:
            return text, summary

        text = self._trace + summary
        footer = "\n… 이전 호출 상세 생략"
        for status in (RUNNING, FAILED):
            for line in reversed(groups[status]):
                if len(text) + 1 + len(line) + len(footer) > 3000:
                    return text + footer, summary
                text += "\n" + line
        return text + footer, summary

    async def _publish(self) -> None:
        self._version += 1
        version = self._version
        async with self._lock:
            if version != self._version:
                return
            text, summary = self._format_status()
            if text == self._sent:
                return
            payload = {
                "text": summary,
                "blocks": [
                    {
                        "type": "section",
                        "text": {"type": "mrkdwn", "text": text},
                        "expand": False,
                    }
                ],
            }
            if self._message_ts is None:
                response = await self.say(payload, thread_ts=self.thread_ts)
                self._message_ts = response["ts"]
            else:
                await self.slack_client.chat_update(
                    channel=self.channel, ts=self._message_ts, **payload
                )
            self._sent = text
