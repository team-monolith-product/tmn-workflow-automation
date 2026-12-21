from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from app import pr_human_prompt

REPO = "team-monolith-product/ped-terraform"
MESSAGE = "style: apply formatting (Prettier, ESLint, tflint, terraform fmt)"
HEAD = "b" * 40


@pytest.fixture
def formatting():
    pr = Mock(number=21, commits=2)
    pr.head.sha = HEAD
    pr.base.repo.id = pr.head.repo.id = 1
    parent = Mock(sha="a" * 40)
    parent.commit.message = "Change"
    commit = Mock(sha=HEAD, parents=[parent])
    commit.commit.message = MESSAGE
    committer = commit.commit.committer
    committer.name = "github-actions[bot]"
    committer.email = "41898282+github-actions[bot]@users.noreply.github.com"
    committer.date = datetime(2026, 12, 21, tzinfo=UTC)
    run = Mock(
        started_at=committer.date - timedelta(seconds=10),
        completed_at=committer.date + timedelta(seconds=10),
        pull_requests=[pr],
    )
    run.app.id = 15368
    parent.get_check_runs.return_value = [run]
    pr.get_commits.return_value = [parent, commit]
    pr.base.repo.get_commit.return_value = commit
    return pr, parent, commit, run


def test_only_formatting_is_exempt(formatting):
    pr, parent, _, run = formatting
    run.completed_at = None
    result = pr_human_prompt.failure(REPO, pr, "")
    assert result["summary"].splitlines()[0] == "대상 커밋: aaaaaaa"
    parent.get_check_runs.assert_called_once_with(
        check_name="format_and_lint", filter="all"
    )


def test_git_fallback_keeps_formatting_exemption(formatting, monkeypatch):
    pr, parent, _, _ = formatting
    monkeypatch.setattr(pr_human_prompt, "PR_COMMIT_LIMIT", 1)
    monkeypatch.setattr(
        pr_human_prompt,
        "git_messages",
        lambda *args: [
            (parent.sha, "Change\n\nHuman Prompt: 요청"),
            (HEAD, MESSAGE + "\n"),
        ],
    )
    assert pr_human_prompt.failure(REPO, pr, "") is None


@pytest.mark.parametrize(
    "case",
    [
        "repo",
        "fork",
        "message",
        "identity",
        "merge",
        "app",
        "pr",
        "before",
        "after",
        "no_job",
    ],
)
def test_unrelated_commits_still_require_prompt(formatting, case):
    pr, parent, commit, run = formatting
    repo = REPO
    parent.commit.message = "Change\n\nHuman Prompt: 요청"
    if case == "repo":
        repo = "team-monolith-product/jce-service-helm"
    elif case == "fork":
        pr.head.repo.id = 2
    elif case == "message":
        commit.commit.message += "\n\nOther changes"
    elif case == "identity":
        commit.commit.committer.email = "dev@example.org"
    elif case == "merge":
        commit.parents.append(Mock())
    elif case == "app":
        run.app.id = 1
    elif case == "pr":
        run.pull_requests = [Mock(number=22)]
    elif case == "before":
        commit.commit.committer.date = run.started_at - timedelta(seconds=1)
    elif case == "after":
        commit.commit.committer.date = run.completed_at + timedelta(seconds=1)
    elif case == "no_job":
        parent.get_check_runs.return_value = []
    result = pr_human_prompt.failure(repo, pr, "")
    assert result["summary"].splitlines()[0] == "대상 커밋: bbbbbbb"
