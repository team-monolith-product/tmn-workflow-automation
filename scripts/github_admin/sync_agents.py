import asyncio
import logging
import os
from dataclasses import dataclass
from time import monotonic

from github import Auth, Github, GithubIntegration, RateLimitExceededException

from app.agents_policy import ORG, OVERRIDE, PATH, blob_text, render
from app.github_deploy import app_auth
from app.helm_promotion import commit_files, repository_access
from app.pr_human_prompt import PROMPT

SOURCE = "tmn-workflow-automation"
SOURCE_ID = 879459566
SOURCE_PATH = "scripts/github_admin/AGENTS.common.md"
INTERVAL = 15 * 60
LOG = logging.getLogger(__name__)

SOURCE_QUERY = """
query($org: String!, $repo: String!, $path: String!, $expression: String!) {
  repository(owner: $org, name: $repo) {
    databaseId isPrivate
    policy: object(expression: $expression) {
      oid ... on Blob { byteSize isBinary isTruncated text }
    }
    ref(qualifiedName: "refs/heads/main") {
      target {
        ... on Commit {
          history(first: 1, path: $path) {
            nodes {
              message
              associatedPullRequests(first: 5) {
                nodes {
                  merged baseRefName repository { databaseId }
                  mergedBy { __typename login }
                  mergeCommit { oid }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

REPOSITORIES = """
query($org: String!, $cursor: String) {
  organization(login: $org) {
    repositories(first: 25, after: $cursor, isFork: false, isArchived: false, orderBy: {field: NAME, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id nameWithOwner isDisabled isFork isArchived
        defaultBranchRef {
          name
          target { ... on Commit { oid tree { entries { name mode oid } } } }
        }
        agents: object(expression: "HEAD:AGENTS.md") {
          oid ... on Blob { byteSize isBinary isTruncated text }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Policy:
    text: str
    commit: str
    prompt: str


def read_policy(github: Github) -> Policy | None:
    variables = {
        "org": ORG,
        "repo": SOURCE,
        "path": SOURCE_PATH,
        "expression": f"refs/heads/main:{SOURCE_PATH}",
    }
    _, response = github.requester.graphql_query(SOURCE_QUERY, variables)
    source = response["data"]["repository"]
    if source["databaseId"] != SOURCE_ID or source["isPrivate"]:
        raise ValueError("공개 원본 저장소를 확인할 수 없습니다.")
    blob = source["policy"]
    if blob is None:
        return None
    common = blob_text(blob)
    render(common, "")
    change = source["ref"]["target"]["history"]["nodes"][0]
    message = change["message"].partition("\n")[2]
    prompt = PROMPT.search(message)
    if not prompt:
        raise ValueError("공통 원본 변경 커밋에 Human Prompt가 없습니다.")
    repo = github.get_repo(f"{ORG}/{SOURCE}", lazy=True)
    for pr in change["associatedPullRequests"]["nodes"]:
        actor = pr["mergedBy"]
        if (
            pr["merged"]
            and pr["repository"]["databaseId"] == SOURCE_ID
            and pr["baseRefName"] == "main"
            and actor
            and actor["__typename"] == "User"
            and pr["mergeCommit"]
            and repo.get_collaborator_permission(actor["login"]) == "admin"
        ):
            merge = pr["mergeCommit"]["oid"]
            approved = repo.get_contents(SOURCE_PATH, ref=merge)
            if (
                approved.sha == blob["oid"]
                and approved.decoded_content == common.encode()
            ):
                return Policy(common, merge, message[prompt.start() :])
    raise ValueError("관리자가 main에 병합한 공통 원본을 확인할 수 없습니다.")


def repositories(github: Github):
    cursor = None
    while True:
        _, data = github.requester.graphql_query(
            REPOSITORIES, {"org": ORG, "cursor": cursor}
        )
        page = data["data"]["organization"]["repositories"]
        for repo in page["nodes"]:
            if (
                repo["nameWithOwner"].split("/")[0] == ORG
                and not repo["isArchived"]
                and not repo["isFork"]
                and not repo["isDisabled"]
                and repo["defaultBranchRef"]
            ):
                yield repo
        if not page["pageInfo"]["hasNextPage"]:
            return
        cursor = page["pageInfo"]["endCursor"]


def current_text(repo: dict) -> str:
    tree = repo["defaultBranchRef"]["target"]["tree"]
    entries = {item["name"]: item for item in tree["entries"]}
    if OVERRIDE in entries:
        raise ValueError("AGENTS.override.md가 존재합니다.")
    entry = entries.get(PATH)
    blob = repo["agents"]
    if entry is None and blob is None:
        return ""
    if (
        not entry
        or entry["mode"] != 0o100644
        or not blob
        or blob["oid"] != entry["oid"]
    ):
        raise ValueError("AGENTS.md 파일 형식 또는 버전이 변경되었습니다.")
    return blob_text(blob)


def publish(target: dict, text: str, policy: Policy) -> str:
    owner, name = target["nameWithOwner"].split("/")
    if owner != ORG:
        raise ValueError("Product 외부 저장소입니다.")
    branch = target["defaultBranchRef"]
    with repository_access(name, "write") as repo:
        if (
            repo.node_id != target["id"]
            or repo.full_name != target["nameWithOwner"]
            or repo.default_branch != branch["name"]
            or repo.fork
            or repo.archived
            or repo.disabled
        ):
            raise ValueError("동기화 대상이 변경되었습니다.")
        return commit_files(
            repo,
            branch["name"],
            branch["target"]["oid"],
            {PATH: text},
            "Sync shared AGENTS.md [skip ci]",
            body=f"Source: https://github.com/{ORG}/{SOURCE}/commit/{policy.commit}\n\n{policy.prompt}",
        )


def reader() -> Github:
    with GithubIntegration(auth=app_auth(), timeout=12) as app:
        install = app.get_org_installation(ORG)
        token = app.get_access_token(
            install.id, {"contents": "read", "pull_requests": "read"}
        ).token
    return Github(auth=Auth.Token(token), timeout=20)


async def sync_once(*, dry_run: bool = True) -> int:
    with await asyncio.to_thread(reader) as github:
        policy = await asyncio.to_thread(read_policy, github)
        if policy is None:
            LOG.info("공통 원본이 없어 동기화를 건너뜁니다.")
            return 0
        verified = monotonic()
        targets = await asyncio.to_thread(lambda: list(repositories(github)))
        changed = failed = 0
        for target in targets:
            name = target["nameWithOwner"]
            if not dry_run and monotonic() - verified >= 60:
                if await asyncio.to_thread(read_policy, github) != policy:
                    LOG.warning("동기화 중 공통 원본이 변경되어 중단합니다.")
                    return failed + 1
                verified = monotonic()
            try:
                current = current_text(target)
                updated = render(policy.text, current)
                if updated == current:
                    continue
                if dry_run:
                    LOG.info("AGENTS.md 변경 예정 %s", name)
                else:
                    await asyncio.sleep(2)
                    oid = await asyncio.to_thread(publish, target, updated, policy)
                    LOG.info("AGENTS.md 동기화 완료 %s %s", name, oid)
                changed += 1
            except RateLimitExceededException:
                raise
            except Exception:
                failed += 1
                LOG.exception("AGENTS.md 동기화 실패 %s", name)
        LOG.info("AGENTS.md 대상 %s 변경 %s 실패 %s", len(targets), changed, failed)
        return failed


async def run_sync() -> None:
    if not (os.getenv("DEPLOY_APP_CLIENT_ID") and os.getenv("DEPLOY_APP_PRIVATE_KEY")):
        return
    while True:
        try:
            await sync_once(dry_run=False)
        except Exception:
            LOG.exception("AGENTS.md 동기화 중단")
        await asyncio.sleep(INTERVAL)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(int(asyncio.run(sync_once()) > 0))
