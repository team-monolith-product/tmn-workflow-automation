import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from github.PullRequest import PullRequest

TITLE = "❌ Human Prompt 누락"
PROMPT = re.compile(r"^Human Prompt:\s*\S", re.MULTILINE)
PR_COMMIT_LIMIT = 250
MESSAGE_LIMIT = 65536
SUMMARY_COMMIT_LIMIT = 7000
GITHUB_ACTIONS_APP_ID = 15368
ACTION_COMMITTER = (
    "github-actions[bot]",
    "41898282+github-actions[bot]@users.noreply.github.com",
)
RUFF = ("style: format and lint code with Ruff", "lint", ACTION_COMMITTER)
HELM = (
    "style: apply Prettier and ESLint formatting",
    "helm-template / helm-template",
    ACTION_COMMITTER,
)
FORMATTERS = {
    "team-monolith-product/ped-terraform": (
        "style: apply formatting (Prettier, ESLint, tflint, terraform fmt)",
        "format_and_lint",
        ACTION_COMMITTER,
    ),
    "team-monolith-product/jce-service-helm": HELM,
    "team-monolith-product/jce-jupyter-hub-helm": HELM,
    "team-monolith-product/tmn-infra-helm": HELM,
    "team-monolith-product/jce-ai-fastapi": RUFF,
    "team-monolith-product/jce-file-api": RUFF,
    "team-monolith-product/tmn-airflow-dag": RUFF,
    "team-monolith-product/ncp-tmn-airflow-dag": RUFF,
    "team-monolith-product/jce-jupyter-lite": (
        "style: apply formatting (prettier, ruff)",
        "format",
        ACTION_COMMITTER,
    ),
    "team-monolith-product/tmn-mlflow-llm": (
        "style: format code with Black",
        "black-format",
        ("GitHub Actions", "actions@github.com"),
    ),
}
FORMAT = """커밋 본문에 해당 작업을 유발한 인간의 프롬프트 원문을 기록해야 합니다.

규격:
```text
{Any normal commit message title}

{Any normal commit message body}
Human Prompt: {Unmodified original human prompt}
```

예시:
```text
Change .ai file anchor point definition

Human Prompt: 모든 ai 파일이 중앙을 기준점으로 삼도록 통일해줘.
```"""


def git_messages(repository: str, pr: PullRequest, token: str) -> list[tuple[str, str]]:
    from app.github_deploy import git_environment

    with tempfile.TemporaryDirectory() as directory:
        environment = git_environment(Path(directory), token)

        def git(*args: str) -> bytes:
            return subprocess.check_output(
                ["git", *args], cwd=directory, env=environment, timeout=120
            )

        git("init", "--bare", "--quiet")
        git("remote", "add", "origin", f"https://github.com/{repository}.git")
        git(
            "fetch",
            "--quiet",
            "--no-tags",
            "--filter=tree:0",
            "origin",
            pr.base.sha,
            pr.head.sha,
        )
        log = git(
            "log",
            "--reverse",
            "-z",
            "--format=%H %B",
            f"{pr.base.sha}..{pr.head.sha}",
        )
        messages = []
        for record in log.decode("utf-8", errors="replace").split("\x00"):
            if record:
                sha, _, message = record.partition(" ")
                messages.append((sha, message))
        return messages


def has_prompt(message: str) -> bool:
    return PROMPT.search(message.partition("\n")[2]) is not None


def is_format_commit(repository: str, pr: PullRequest, sha: str, message: str) -> bool:
    formatter = FORMATTERS.get(repository)
    if not formatter or message.removesuffix("\n") != formatter[0]:
        return False
    if not pr.head.repo or pr.head.repo.id != pr.base.repo.id:
        return False
    _, job, identity = formatter
    commit = pr.base.repo.get_commit(sha)
    committer = commit.commit.committer
    if len(commit.parents) != 1 or (committer.name, committer.email) != identity:
        return False
    return any(
        run.app.id == GITHUB_ACTIONS_APP_ID
        and run.started_at
        and run.started_at <= committer.date <= (run.completed_at or datetime.now(UTC))
        and any(link.number == pr.number for link in run.pull_requests)
        for run in commit.parents[0].get_check_runs(check_name=job, filter="all")
    )


def failure(repository: str, pr: PullRequest, token: str) -> dict[str, str] | None:
    messages: list[tuple[str, str]] = []
    if pr.commits <= PR_COMMIT_LIMIT:
        messages = [(c.sha, c.commit.message) for c in pr.get_commits()]

    def complete() -> bool:
        return (
            bool(messages)
            and len(messages) == pr.commits
            and messages[-1][0] == pr.head.sha
        )

    if not complete() or any(
        len(message) >= MESSAGE_LIMIT and not has_prompt(message)
        for _, message in messages
    ):
        messages = git_messages(repository, pr, token)
        if not complete():
            raise RuntimeError("PR 커밋 전체를 확인할 수 없습니다.")
    missing = [
        sha[:7]
        for sha, message in messages
        if not has_prompt(message)
        and not is_format_commit(repository, pr, sha, message)
    ]
    if not missing:
        return None
    output = {
        "title": TITLE,
        "summary": f"대상 커밋: {', '.join(missing[:SUMMARY_COMMIT_LIMIT])}\n\n{FORMAT}",
    }
    if len(missing) > SUMMARY_COMMIT_LIMIT:
        output["text"] = (
            f"대상 커밋 (계속): {', '.join(missing[SUMMARY_COMMIT_LIMIT:])}"
        )
    return output
