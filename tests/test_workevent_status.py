import asyncio
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from app import workevent_status
from scripts.sync_workevent_status import PRESENCE_CHANNEL_ID, WANTEDSPACE_BOT_USER_ID

EVENT = {
    "type": "message",
    "channel": PRESENCE_CHANNEL_ID,
    "user": WANTEDSPACE_BOT_USER_ID,
    "text": ":relaxed:*홍길동* *`자리비움중`* 입니다 (업무시작: `/wns in`)",
}


def register(monkeypatch, main):
    monkeypatch.setattr(workevent_status, "main", main)
    app = Mock()
    workevent_status.register_workevent_status_middleware(app)
    return app.middleware.call_args.args[0]


def test_presence_message_syncs_immediately(monkeypatch):
    main = Mock()
    middleware = register(monkeypatch, main)
    proceed = AsyncMock()
    asyncio.run(middleware({"event": EVENT}, proceed))
    proceed.assert_awaited_once_with()
    main.assert_called_once_with()


@pytest.mark.parametrize(
    "event",
    [
        {},
        dict(EVENT, type="app_mention"),
        dict(EVENT, channel="C1"),
        dict(EVENT, user="U1"),
        dict(EVENT, text="*연차 신청*"),
    ],
)
def test_unrelated_events_pass_through(monkeypatch, event):
    main = Mock()
    proceed = AsyncMock()
    asyncio.run(register(monkeypatch, main)({"event": event}, proceed))
    proceed.assert_awaited_once_with()
    main.assert_not_called()


def test_burst_is_merged_into_one_following_sync(monkeypatch):
    started, release = Event(), Event()

    def block():
        started.set()
        release.wait(5)

    main = Mock(side_effect=block)

    async def scenario():
        middleware = register(monkeypatch, main)
        body = {"event": EVENT}
        first = asyncio.create_task(middleware(body, AsyncMock()))
        await asyncio.to_thread(started.wait, 5)
        rest = [asyncio.create_task(middleware(body, AsyncMock())) for _ in range(5)]
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, *rest)

    asyncio.run(scenario())
    assert main.call_count == 2
