import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from scripts.sync_workevent_status import (
    PRESENCE_CHANNEL_ID,
    main,
    parse_presence,
)


def register_workevent_status_middleware(app) -> None:
    running = asyncio.Lock()
    queued = False

    @app.middleware
    async def sync_on_presence_change(
        body: dict[str, Any], next: Callable[[], Awaitable[None]]
    ) -> None:
        nonlocal queued
        await next()

        event = body.get("event", {})
        if (
            event.get("type") != "message"
            or event.get("channel") != PRESENCE_CHANNEL_ID
            or parse_presence(event) is None
            or queued
        ):
            return

        queued = True
        async with running:
            queued = False
            await asyncio.to_thread(main)
