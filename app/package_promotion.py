import asyncio
import json
import re
import tomllib
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Path

from app.helm_promotion import (
    bearer_token,
    commit_files,
    read,
    repository_access,
    verify_actions_token,
)

router = APIRouter()
AUDIENCE = "https://wfa.codle.io/github/package-promotion"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?"


def targets(source: str, env: str) -> list[tuple[str, str, str]]:
    if source == "tmn-stateless-hub":
        return [
            (
                "tmn-dockerfile",
                f"stateless-hub/requirements-{env}-server.txt",
                "jupyterhub",
            )
        ]
    if source == "jce-codle-jlext":
        package = "jcejlext"
    elif source == "jce-theme-light-jlext":
        package = "jcetheme_light"
    else:
        raise HTTPException(403, "배포가 허용된 패키지가 아닙니다.")
    return [
        ("jce-js-dockerfile", f"jupyterlab4/requirements-{env}-server.txt", package),
        (
            "jce-jupyter-lite",
            f"requirements-{env}-extensions.txt",
            package.replace("_", "-"),
        ),
    ]


def update_pin(text: str, package: str, version: str, *, insert: bool = False) -> str:
    pattern = rf"^{re.escape(package)}==[^\s;#]+(?=[ \t]*(?:#.*)?\r?$)"
    updated, count = re.subn(pattern, f"{package}=={version}", text, flags=re.MULTILINE)
    if (
        insert
        and not count
        and not re.search(rf"^{re.escape(package)}==", text, re.MULTILINE)
    ):
        return f"{package}=={version}\n{text}"
    if count != 1:
        raise HTTPException(422, f"{package} 버전 지정이 하나여야 합니다.")
    return updated


def published_head(repo, branch: str, sha: str, version: str) -> str:
    head = repo.get_branch(branch).commit
    if head.sha != sha and not (
        branch == "develop" and [p.sha for p in head.parents] == [sha]
    ):
        raise HTTPException(409, "패키지 소스 브랜치가 갱신되었습니다.")
    if repo.name == "tmn-stateless-hub":
        current = tomllib.loads(read(repo, "pyproject.toml", head.sha))["project"][
            "version"
        ]
    else:
        current = json.loads(read(repo, "package.json", head.sha))["version"]
        current = re.sub(r"-(a|b|rc)([0-9]+)$", r"\1\2", current)
    if current != version:
        raise HTTPException(409, "소스와 배포한 패키지 버전이 다릅니다.")
    return head.sha


def promote_package(token: str, version: str) -> dict[str, str]:
    claims = verify_actions_token(token, f"{AUDIENCE}/{version}", "package-promotion")
    repository = claims["repository"]
    ref = claims["ref"]
    workflow = f"{repository}/.github/workflows/upload-package.yml@"
    if (
        claims["event_name"] != "push"
        or ref not in {"refs/heads/main", "refs/heads/develop"}
        or claims["job_workflow_sha"] != claims["sha"]
        or claims["job_workflow_ref"] not in {workflow + ref, workflow + claims["sha"]}
    ):
        raise HTTPException(403, "패키지 업로드 워크플로만 허용됩니다.")
    branch = ref.split("/")[-1]
    source = repository.split("/")[1]
    destinations = targets(source, "prd" if branch == "main" else "dev")
    result = {}
    with repository_access(source, "read") as origin:
        if str(origin.id) != claims["repository_id"]:
            raise HTTPException(403, "소스 저장소 ID가 일치하지 않습니다.")
        revision = published_head(origin, branch, claims["sha"], version)
        for name, path, package in destinations:
            with repository_access(name, "write") as repo:
                head = repo.get_branch(branch).commit.sha
                original = read(repo, path, head)
                updated = update_pin(
                    original, package, version, insert=name == "jce-js-dockerfile"
                )
                if origin.get_branch(branch).commit.sha != revision:
                    raise HTTPException(409, "패키지 소스 브랜치가 갱신되었습니다.")
                result[name] = commit_files(
                    repo,
                    branch,
                    head,
                    {path: updated} if updated != original else {},
                    f"Update {package} to {version}",
                )
    return result


@router.post("/github/package-promotion/{version}")
async def receive_package(
    version: Annotated[str, Path(pattern=f"^{VERSION}$", max_length=64)],
    authorization: str = Header(""),
):
    return await asyncio.to_thread(
        promote_package, bearer_token(authorization), version
    )
