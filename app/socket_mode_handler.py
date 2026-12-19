"""
즉시 envelope ack를 전송하는 Socket Mode 핸들러

기본 AsyncSocketModeHandler는 이벤트 핸들러 완료 후 ack를 전송하므로,
LLM 호출 등 오래 걸리는 핸들러에서 Slack이 ~20초 후 이벤트를 재전송합니다.
events_api 타입만 ack를 먼저 전송하고 처리를 백그라운드로 위임합니다.
"""

from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
from slack_bolt.adapter.socket_mode.async_internals import run_async_bolt_app
from slack_sdk.socket_mode.async_client import AsyncBaseSocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from app.background import run_in_background


class AsyncImmediateAckSocketModeHandler(AsyncSocketModeHandler):
    """events_api에 대해 envelope ack를 즉시 전송하는 Socket Mode 핸들러."""

    async def handle(
        self, client: AsyncBaseSocketModeClient, req: SocketModeRequest
    ) -> None:
        if req.type != "events_api":
            await super().handle(client, req)
            return

        await client.send_socket_mode_response(
            SocketModeResponse(envelope_id=req.envelope_id)
        )
        run_in_background("Socket Mode event", run_async_bolt_app(self.app, req))
