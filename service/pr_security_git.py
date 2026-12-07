import base64
from collections.abc import Callable
from contextlib import contextmanager
import os
from pathlib import Path
import re
import subprocess
import tempfile
from zipfile import ZipFile

from service.pr_security_review import CommitSecurityReview, inspect_repository, review
from service.pr_security_source import RepositorySource
from service.review_budget import ReviewBudget


@contextmanager
def open_repository(repository: str, token: str):
    if not re.fullmatch(r"team-monolith-product/[A-Za-z0-9_.-]+", repository):
        raise ValueError("Invalid GitHub repository")
    url = f"https://github.com/{repository}.git"
    credential = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credential}",
    }
    with tempfile.TemporaryDirectory() as directory:

        def git(*args, output=subprocess.PIPE):
            return subprocess.run(
                ["git", "-c", f"core.hooksPath={os.devnull}", *args],
                cwd=directory,
                env=env,
                check=True,
                stdout=output,
                stderr=subprocess.PIPE,
                timeout=180,
            ).stdout

        git("init", "--bare")
        git("remote", "add", "origin", url)
        git("config", "remote.origin.promisor", "true")
        git("config", "remote.origin.partialclonefilter", "blob:none")
        yield git


def review_repository(
    repository: str,
    base: str,
    head: str,
    token: str,
    *,
    context: str = "",
    source_token: Callable[[], str] | None = None,
) -> CommitSecurityReview:
    if not all(re.fullmatch(r"[0-9a-f]{40}", oid) for oid in (base, head)):
        raise ValueError("Invalid GitHub change identity")
    budget = ReviewBudget()
    with open_repository(
        repository, token
    ) as git, tempfile.TemporaryDirectory() as work:
        archive, merge_base = package_repository(git, base, head, Path(work))
        source = RepositorySource(repository, source_token or (lambda: token))
        evidence = inspect_repository(archive, base, merge_base, head, budget, source)
    return review(head, evidence, context, budget)


def package_repository(git, base: str, head: str, work: Path) -> tuple[Path, str]:
    git("fetch", "--no-tags", "--filter=blob:none", "origin", base, head)
    merge_base = git("merge-base", base, head).decode("ascii").strip()
    remote = git("remote", "get-url", "origin").decode().strip()
    snapshot = work / "repository.git"
    git("init", "--bare", "--template=", str(snapshot))
    git(
        "-C",
        str(snapshot),
        "fetch",
        "--depth=1",
        "--no-tags",
        "--no-recurse-submodules",
        "--no-write-fetch-head",
        remote,
        f"{base}:refs/heads/base",
        f"{merge_base}:refs/heads/merge-base",
        f"{head}:refs/heads/head",
    )
    git("-C", str(snapshot), "symbolic-ref", "HEAD", "refs/heads/head")

    archive = work / "repository.zip"
    with ZipFile(archive, "w") as bundle:
        for name in ("HEAD", "config", "shallow", "packed-refs"):
            path = snapshot / name
            if path.is_file():
                bundle.write(path, path.relative_to(work))
        for name in ("objects", "refs"):
            for path in (snapshot / name).rglob("*"):
                bundle.write(path, path.relative_to(work))
    return archive, merge_base
