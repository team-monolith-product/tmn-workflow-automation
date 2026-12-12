import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from github import RateLimitExceededException

from scripts.github_admin import sync_pr_checks as sync


def test_open_pulls_scopes_search_deduplicates_and_prioritizes_renovate(monkeypatch):
    app = Mock()
    app.get_org_installation.return_value.id = 42
    app.get_access_token.return_value.token = "read-only"
    client = Mock()
    monkeypatch.setattr(sync, "app_auth", Mock())
    monkeypatch.setattr(sync, "GithubIntegration", lambda **kw: nullcontext(app))
    monkeypatch.setattr(sync, "Github", lambda **kw: nullcontext(client))

    def issue(owner, number, user=5):
        return SimpleNamespace(
            repository_url=f"https://api.github.com/repos/{owner}/demo",
            number=number,
            user=SimpleNamespace(id=user),
        )

    results = Mock(incomplete_results=False, totalCount=2)
    results.__iter__ = Mock(
        return_value=iter(
            [
                issue(sync.ORG, 1),
                issue(sync.ORG, 1),
                issue("other", 2),
                issue(sync.ORG, 3, sync.RENOVATE_ID),
            ]
        )
    )
    client.search_issues.return_value = results
    assert sync.open_pulls() == (42, [(f"{sync.ORG}/demo", 3), (f"{sync.ORG}/demo", 1)])
    app.get_access_token.assert_called_once_with(42, {"pull_requests": "read"})
    client.search_issues.assert_called_once_with(
        f"org:{sync.ORG} is:pr is:open archived:false", sort="updated", order="desc"
    )


async def test_refresh_isolates_errors_and_never_requests_ai(monkeypatch):
    monkeypatch.setattr(sync, "open_pulls", lambda: (42, [("org/a", 1), ("org/b", 2)]))
    prepare = Mock(side_effect=[RuntimeError(), True])
    monkeypatch.setattr(sync, "prepare_review", prepare)
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    assert await sync.sync_once() == 1
    assert prepare.call_args_list == [call("org/a", 1, 42), call("org/b", 2, 42)]
    prepare.side_effect = RateLimitExceededException(403, {}, {})
    with pytest.raises(RateLimitExceededException):
        await sync.sync_once()
    assert prepare.call_count == 3


async def test_background_sync_runs_on_start_retries_and_stops(monkeypatch):
    monkeypatch.delenv("DEPLOY_APP_PRIVATE_KEY", raising=False)
    once = AsyncMock(side_effect=[RuntimeError(), 1, 0])
    monkeypatch.setattr(sync, "sync_once", once)
    await sync.run_sync()
    once.assert_not_awaited()
    monkeypatch.setenv("DEPLOY_APP_CLIENT_ID", "app")
    monkeypatch.setenv("DEPLOY_APP_PRIVATE_KEY", "test")
    sleep = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
    monkeypatch.setattr(sync.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await sync.run_sync()
    assert sleep.await_args_list == [
        call(sync.RETRY),
        call(sync.RETRY),
        call(sync.INTERVAL),
    ]
