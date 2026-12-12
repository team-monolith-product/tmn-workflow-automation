"""열린 PR의 누락된 검사를 복구하고 웹훅 이후의 상태와 맞춥니다."""

import asyncio
import logging
import os

from github import Auth, Github, GithubIntegration, RateLimitExceededException

from app.github_deploy import app_auth
from app.pr_security import prepare_review
from app.pr_self_review import RENOVATE_ID

ORG = "team-monolith-product"
LOG = logging.getLogger(__name__)
INTERVAL = 12 * 60 * 60
RETRY = 15 * 60


def open_pulls() -> tuple[int, list[tuple[str, int]]]:
    with GithubIntegration(auth=app_auth(), timeout=12) as app:
        installation = app.get_org_installation(ORG).id
        token = app.get_access_token(installation, {"pull_requests": "read"}).token
    with Github(auth=Auth.Token(token), timeout=20, per_page=100) as github:
        results = github.search_issues(
            f"org:{ORG} is:pr is:open archived:false", sort="updated", order="desc"
        )
        targets = {}
        for issue in results:
            repository = issue.repository_url.split("/repos/")[-1]
            if repository.startswith(f"{ORG}/") and repository.count("/") == 1:
                targets[repository, issue.number] = issue.user.id != RENOVATE_ID
        if results.incomplete_results or results.totalCount > len(targets):
            LOG.warning(
                "PR 검색 결과 일부 누락: %s/%s", len(targets), results.totalCount
            )
        return installation, sorted(targets, key=targets.__getitem__)


async def sync_once() -> int:
    installation, targets = await asyncio.to_thread(open_pulls)
    failed = 0
    for repository, number in targets:
        try:
            await asyncio.to_thread(prepare_review, repository, number, installation)
        except RateLimitExceededException:
            raise
        except Exception:
            failed += 1
            LOG.exception("PR 검사 동기화 실패: %s#%s", repository, number)
        await asyncio.sleep(1)
    LOG.info("PR 검사 동기화 대상 %s건 중 실패 %s건", len(targets), failed)
    return failed


async def run_sync() -> None:
    if not (os.getenv("DEPLOY_APP_CLIENT_ID") and os.getenv("DEPLOY_APP_PRIVATE_KEY")):
        return
    while True:
        try:
            await sync_once()
        except Exception:
            LOG.exception("PR 검사 동기화를 시작하거나 완료하지 못했습니다.")
            await asyncio.sleep(RETRY)
        else:
            await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    raise SystemExit(int(asyncio.run(sync_once()) > 0))
