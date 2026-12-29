import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from app.background import run_in_background
from scripts.sync_workevent_status import main
from service.presence import PRESENCE_CHANNEL_ID, parse_presence


def register_workevent_status_middleware(app) -> None:
    running = asyncio.Lock()
    queued = False

    async def sync() -> None:
        nonlocal queued
        async with running:
            queued = False
            await asyncio.to_thread(main)

    @app.middleware
    async def sync_on_presence_change(
        body: dict[str, Any], next: Callable[[], Awaitable[None]]
    ) -> None:
        nonlocal queued
        await next()

        event = body.get("event", {})
        if (
            event.get("type") == "message"
            and event.get("channel") == PRESENCE_CHANNEL_ID
            and parse_presence(event)
            and not queued
        ):
            queued = True
            run_in_background("Workevent status sync", sync())
