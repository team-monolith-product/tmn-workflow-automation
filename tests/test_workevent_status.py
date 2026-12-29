import asyncio
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.async_request import AsyncBoltRequest

from app import background, workevent_status
from service.presence import PRESENCE_CHANNEL_ID, WANTEDSPACE_BOT_USER_ID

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


async def finish_background():
    await asyncio.gather(*background._tasks, return_exceptions=True)


async def receive(middleware, event):
    proceed = AsyncMock()
    await middleware({"event": event}, proceed)
    proceed.assert_awaited_once_with()
    await finish_background()


def test_presence_message_syncs_immediately(monkeypatch):
    main = Mock()
    asyncio.run(receive(register(monkeypatch, main), EVENT))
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
    asyncio.run(receive(register(monkeypatch, main), event))
    main.assert_not_called()


def test_burst_is_merged_into_one_following_sync(monkeypatch):
    started, release = Event(), Event()

    def block():
        started.set()
        release.wait(5)

    main = Mock(side_effect=block)

    async def scenario():
        middleware = register(monkeypatch, main)
        await middleware({"event": EVENT}, AsyncMock())
        await asyncio.to_thread(started.wait, 5)
        for _ in range(5):
            await middleware({"event": EVENT}, AsyncMock())
        release.set()
        await finish_background()

    asyncio.run(scenario())
    assert main.call_count == 2


def test_failed_sync_does_not_block_next_event(monkeypatch):
    main = Mock(side_effect=[RuntimeError(), None])

    async def scenario():
        middleware = register(monkeypatch, main)
        await receive(middleware, EVENT)
        await receive(middleware, EVENT)

    asyncio.run(scenario())
    assert main.call_count == 2


def test_syncs_even_when_following_middleware_fails(monkeypatch):
    main = Mock()
    monkeypatch.setattr(workevent_status, "main", main)

    async def authorize():
        return AuthorizeResult(enterprise_id=None, team_id="T1", bot_token="local")

    async def scenario():
        app = AsyncApp(signing_secret="local", authorize=authorize)
        workevent_status.register_workevent_status_middleware(app)
        failing = AsyncMock(side_effect=RuntimeError())

        @app.middleware
        async def knowledge(next):
            await failing()

        await app.async_dispatch(
            AsyncBoltRequest(
                mode="socket_mode",
                body={"type": "event_callback", "team_id": "T1", "event": EVENT},
            )
        )
        failing.assert_awaited_once_with()
        await finish_background()

    asyncio.run(scenario())
    main.assert_called_once_with()
