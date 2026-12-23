import asyncio
import base64
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from github import RateLimitExceededException

from app import agents_policy as policy
from scripts.github_admin import sync_agents as sync

PROMPT = "Human Prompt: 첫 줄\n\n두 번째 줄"
SOURCE = sync.Policy("공통\n", "a" * 40, PROMPT)


def blob(text):
    return dict(
        oid="file",
        text=text,
        isBinary=False,
        isTruncated=False,
        byteSize=len(text.encode()),
    )


def target(text=None):
    entries = [] if text is None else [dict(name=sync.PATH, mode=0o100644, oid="file")]
    return dict(
        id="repo-id",
        nameWithOwner=f"{sync.ORG}/example",
        isArchived=False,
        isFork=False,
        isDisabled=False,
        defaultBranchRef=dict(
            name="master", target=dict(oid="base", tree=dict(entries=entries))
        ),
        agents=blob(text) if text is not None else None,
    )


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        ("", ""),
        ("# Local\r\n\r\n세부 내용", "\n# Local\r\n\r\n세부 내용"),
        ("\nold\n", "\nold\n"),
        ("\r\nold\r\n", "\r\nold\r\n"),
        ("\ufeffrules", "\n\ufeffrules"),
    ],
)
def test_only_managed_prefix_changes(project, expected):
    legacy = f"{policy.START}\nfirst\n{policy.END}\n{project}"
    rendered = policy.render("second", legacy)
    assert rendered == f"{policy.START}\n\nsecond\n\n{policy.END}\n{expected}"
    assert policy.render("second\n", project) == rendered
    assert policy.render("second\n", rendered) == rendered
    assert policy.split_agents(rendered) == (policy.render("second", ""), expected)


@pytest.mark.parametrize(
    "invalid",
    [
        policy.START,
        policy.END,
        "prefix" + policy.render("a", ""),
        policy.render("a", "") * 2,
    ],
)
def test_ambiguous_boundaries_are_never_overwritten(invalid):
    with pytest.raises(ValueError, match="경계"):
        policy.render("new", invalid)


def test_limit_is_in_bytes_and_never_truncates_project():
    text = "가" * ((policy.LIMIT - len(policy.render("a", ""))) // 3)
    assert policy.render("a", text).endswith(text)
    with pytest.raises(ValueError, match="32 KiB"):
        policy.render("a", text + "가")


@pytest.mark.parametrize(
    ("case", "blocked"),
    [
        ("project", False),
        ("untouched", False),
        ("unmanaged", False),
        ("replace", True),
        ("override", True),
        ("delete", True),
        ("boundary", True),
        ("oversized", True),
        ("truncated", True),
        ("rename", True),
    ],
)
def test_pull_request_scope(case, blocked):
    pr = Mock(changed_files=1)
    repo = pr.base.repo
    repo.owner.login = sync.ORG
    repo.fork = False
    repo.default_branch = pr.base.ref = "main"
    pr.get_files.return_value = [
        SimpleNamespace(filename=sync.PATH, previous_filename=None)
    ]
    files = dict(
        base=blob(policy.render("common", "old")),
        head=blob(policy.render("common", "new")),
        override=None,
    )
    if case == "unmanaged":
        files.update(base=blob("old"), head=blob("new"))
    elif case == "replace":
        files["head"] = blob(policy.render("replacement", "new"))
    elif case == "override":
        files["override"] = {"oid": "other"}
    elif case in ("delete", "rename", "untouched"):
        files["head"] = None
        if case != "delete":
            pr.get_files.return_value = [
                SimpleNamespace(
                    filename="another",
                    previous_filename=sync.PATH if case == "rename" else None,
                )
            ]
    elif case == "boundary":
        files["head"] = blob(policy.START)
    elif case == "oversized":
        files["head"] = blob(policy.render("common", "") + "x" * policy.LIMIT)
    elif case == "truncated":
        files["head"]["isTruncated"] = True
    repo.requester.graphql_query.return_value = {}, {"data": {"repository": files}}
    assert bool(policy.failure(pr)) is blocked
    repo.fork = True
    assert policy.failure(pr) is None
    repo.requester.graphql_query.assert_called_once()


def test_refuse_links_overrides_and_partial_reads():
    repo = target("old")
    entry = repo["defaultBranchRef"]["target"]["tree"]["entries"][0]
    for change in ({"mode": 0o120000}, {"name": sync.OVERRIDE}, {"oid": "other"}):
        with pytest.raises(ValueError, match="AGENTS"):
            sync.current_text(target_with_entry(entry | change))
    for change in (
        {"isTruncated": True},
        {"isBinary": True},
        {"text": None},
        {"byteSize": 20},
    ):
        with pytest.raises(ValueError, match="UTF-8"):
            sync.current_text(repo | {"agents": repo["agents"] | change})


def target_with_entry(entry):
    repo = target("old")
    repo["defaultBranchRef"]["target"]["tree"]["entries"] = [entry]
    return repo


def test_repository_pagination_restricts_to_product():
    github = Mock()

    def page(nodes, cursor):
        result = dict(
            nodes=nodes, pageInfo=dict(hasNextPage=bool(cursor), endCursor=cursor)
        )
        return {}, {"data": {"organization": {"repositories": result}}}

    skipped = [target() | {key: True} for key in ("isFork", "isArchived", "isDisabled")]
    skipped.extend(
        [
            target() | {"nameWithOwner": "team-monolith-contents/example"},
            target() | {"defaultBranchRef": None},
        ]
    )
    github.requester.graphql_query.side_effect = [
        page(skipped, "next"),
        page([target()], None),
    ]
    assert list(sync.repositories(github)) == [target()]
    assert github.requester.graphql_query.call_args.args[1] == {
        "org": sync.ORG,
        "cursor": "next",
    }


@pytest.fixture
def source():
    github = Mock()
    repo = github.get_repo.return_value
    repo.get_collaborator_permission.return_value = "admin"
    repo.get_contents.return_value.sha = "file"
    repo.get_contents.return_value.decoded_content = SOURCE.text.encode()
    pull = dict(
        merged=True,
        baseRefName="main",
        mergedBy={"login": "owner", "__typename": "User"},
        mergeCommit={"oid": SOURCE.commit},
        repository={"databaseId": sync.SOURCE_ID},
    )
    change = dict(
        message="title\n\ndetail\n\n" + PROMPT, associatedPullRequests={"nodes": [pull]}
    )
    root = dict(
        databaseId=sync.SOURCE_ID,
        isPrivate=False,
        policy=blob(SOURCE.text),
        ref={"target": {"history": {"nodes": [change]}}},
    )
    github.requester.graphql_query.return_value = {}, {"data": {"repository": root}}
    return SimpleNamespace(
        github=github, repo=repo, root=root, pull=pull, change=change
    )


def test_verified_public_source_preserves_prompt(source):
    assert sync.read_policy(source.github) == SOURCE
    source.repo.get_contents.assert_called_once_with(
        sync.SOURCE_PATH, ref=SOURCE.commit
    )
    source.root["policy"] = None
    assert sync.read_policy(source.github) is None


@pytest.mark.parametrize(
    "case",
    [
        "private",
        "renamed",
        "fork",
        "branch",
        "bot",
        "unmerged",
        "not_admin",
        "different",
        "blank",
        "prompt",
    ],
)
def test_unapproved_source_cannot_publish(source, case):
    if case == "private":
        source.root["isPrivate"] = True
    elif case == "renamed":
        source.root["databaseId"] = 1
    elif case == "fork":
        source.pull["repository"]["databaseId"] = 2
    elif case == "branch":
        source.pull["baseRefName"] = "develop"
    elif case == "bot":
        source.pull["mergedBy"]["__typename"] = "Bot"
    elif case == "unmerged":
        source.pull["merged"] = False
    elif case == "not_admin":
        source.repo.get_collaborator_permission.return_value = "write"
    elif case == "different":
        source.repo.get_contents.return_value.sha = "changed"
    elif case == "blank":
        source.root["policy"] = blob(" \n")
    elif case == "prompt":
        source.change["message"] = "Human Prompt: subject only"
    with pytest.raises(ValueError, match="원본"):
        sync.read_policy(source.github)


def test_one_scoped_commit_pinned_to_snapshot(monkeypatch):
    repo = Mock(
        node_id="repo-id",
        full_name=f"{sync.ORG}/example",
        default_branch="master",
        fork=False,
        archived=False,
        disabled=False,
    )
    graph = repo.requester.graphql_query
    graph.return_value = {}, {
        "data": {"createCommitOnBranch": {"commit": {"oid": "new"}}}
    }
    access = Mock(return_value=nullcontext(repo))
    monkeypatch.setattr(sync, "repository_access", access)
    assert sync.publish(target(), "공통", SOURCE) == "new"
    access.assert_called_once_with("example", "write")
    args = graph.call_args.args[1]["input"]
    assert args["branch"] == {
        "repositoryNameWithOwner": repo.full_name,
        "branchName": "master",
    }
    assert args["expectedHeadOid"] == "base"
    assert args["fileChanges"] == {
        "additions": [
            {
                "path": "AGENTS.md",
                "contents": base64.b64encode("공통".encode()).decode(),
            }
        ]
    }
    assert args["message"]["body"].endswith(PROMPT)
    assert SOURCE.commit in args["message"]["body"]
    assert "[skip ci]" in args["message"]["headline"]
    repo.default_branch = "main"
    with pytest.raises(ValueError, match="대상"):
        sync.publish(target(), "공통", SOURCE)
    graph.assert_called_once()


async def test_dry_run_is_default_and_failures_are_isolated(monkeypatch):
    monkeypatch.setattr(sync, "reader", lambda: nullcontext(Mock()))
    read = Mock(return_value=None)
    monkeypatch.setattr(sync, "read_policy", read)
    targets = Mock(
        return_value=[
            target(policy.render(SOURCE.text, "")),
            target(),
            target("project"),
        ]
    )
    monkeypatch.setattr(sync, "repositories", targets)
    publish = Mock(side_effect=[RuntimeError("changed head"), "ok"])
    monkeypatch.setattr(sync, "publish", publish)
    sleep = AsyncMock()
    monkeypatch.setattr(sync.asyncio, "sleep", sleep)
    assert await sync.sync_once() == 0
    targets.assert_not_called()
    read.return_value = SOURCE
    assert await sync.sync_once() == 0
    publish.assert_not_called()
    assert await sync.sync_once(dry_run=False) == 1
    assert publish.call_count == 2
    assert publish.call_args.args[1] == policy.render(SOURCE.text, "project")
    assert sleep.await_args_list == [call(2), call(2)]
    publish.side_effect = RateLimitExceededException(403, {}, {})
    with pytest.raises(RateLimitExceededException):
        await sync.sync_once(dry_run=False)


async def test_recheck_source_before_continuing_long_batch(monkeypatch):
    monkeypatch.setattr(sync, "reader", lambda: nullcontext(Mock()))
    monkeypatch.setattr(sync, "monotonic", Mock(side_effect=[0, 0, 61]))
    monkeypatch.setattr(sync, "read_policy", Mock(side_effect=[SOURCE, None]))
    monkeypatch.setattr(sync, "repositories", Mock(return_value=[target(), target()]))
    monkeypatch.setattr(sync.asyncio, "sleep", AsyncMock())
    publish = Mock()
    monkeypatch.setattr(sync, "publish", publish)
    assert await sync.sync_once(dry_run=False) == 1
    publish.assert_called_once()


async def test_server_cadence_and_missing_credentials(monkeypatch):
    monkeypatch.delenv("DEPLOY_APP_PRIVATE_KEY", raising=False)
    once = AsyncMock(side_effect=RuntimeError())
    monkeypatch.setattr(sync, "sync_once", once)
    await sync.run_sync()
    once.assert_not_awaited()
    monkeypatch.setenv("DEPLOY_APP_PRIVATE_KEY", "private")
    monkeypatch.setenv("DEPLOY_APP_CLIENT_ID", "client")
    sleep = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(sync.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await sync.run_sync()
    once.assert_awaited_once_with(dry_run=False)
    sleep.assert_awaited_once_with(900)
