import asyncio
import base64
import hashlib
import json
import re
from contextlib import contextmanager
from typing import Annotated, Literal

import jwt
import yaml
from fastapi import APIRouter, Header, HTTPException, Request
from github import (
    Auth,
    Github,
    GithubException,
    GithubIntegration,
)
from pydantic import BaseModel, ConfigDict, Field

from app.github_deploy import app_auth, installation_token

router = APIRouter()
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://wfa.codle.io/github/helm-promotion"
KEYS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)
OWNER = "team-monolith-product"
SHARED = OWNER + "/tmn-gh-actions/.github/workflows/build_v2.yml@refs/heads/"
COMMIT = """
mutation($input: CreateCommitOnBranchInput!) {
  createCommitOnBranch(input:$input) { commit { oid } }
}
"""


class Build(BaseModel):
    model_config = ConfigDict(extra="forbid")
    helm_repository: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*-helm$", max_length=100)
    tag: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
    branches: list[Literal["main", "develop"]] = Field(min_length=1, max_length=2)
    files: list[
        Annotated[
            str,
            Field(
                pattern=r"^(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml$",
                max_length=256,
            ),
        ]
    ] = Field(min_length=1, max_length=64)
    field: str = Field(
        pattern=r"^(?:[A-Za-z0-9_-]+\.)*(?:image|images\.[A-Za-z0-9_-]+)\.tag$",
        max_length=160,
    )


def verify_actions_token(token: str, audience: str, environment: str) -> dict:
    try:
        key = KEYS.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            issuer=ISSUER,
            audience=audience,
            options={
                "require": [
                    "exp",
                    "iat",
                    "nbf",
                    "sub",
                    "sha",
                    "repository_id",
                    "repository_owner_id",
                    "repository",
                    "ref",
                    "workflow_ref",
                    "job_workflow_sha",
                    "job_workflow_ref",
                    "event_name",
                    "runner_environment",
                    "environment",
                ]
            },
        )
    except jwt.PyJWKClientConnectionError as error:
        raise HTTPException(503, "GitHub 서명 키 조회 실패") from error
    except jwt.PyJWTError as error:
        raise HTTPException(401, "유효하지 않은 빌드 서명") from error
    repository = claims["repository"]
    ref = claims["ref"]
    if not (
        claims["repository_owner_id"] == "93132774"
        and re.fullmatch(r"team-monolith-product/[A-Za-z0-9_.-]+", repository)
        and ref in {"refs/heads/main", "refs/heads/master", "refs/heads/develop"}
        and claims["event_name"] in {"push", "workflow_dispatch"}
        and claims["runner_environment"] == "github-hosted"
        and claims["environment"] == environment
        and all(
            re.fullmatch(r"[0-9a-f]{40}", claims[k])
            for k in ("sha", "job_workflow_sha")
        )
        and re.fullmatch(r"[1-9][0-9]{0,19}", claims["repository_id"])
        and re.fullmatch(
            re.escape(repository)
            + r"/\.github/workflows/[\w.-]+\.ya?ml@"
            + re.escape(ref),
            claims["workflow_ref"],
        )
    ):
        raise HTTPException(403, "배포가 허용된 빌드가 아닙니다.")
    return claims


def identify(token: str, body: bytes) -> dict:
    audience = AUDIENCE + "#" + hashlib.sha256(body).hexdigest()
    claims = verify_actions_token(token, audience, "helm-promotion")
    allowed = {SHARED + "main"}
    if claims["ref"] == "refs/heads/develop":
        allowed.add(SHARED + "develop")
    if claims["job_workflow_ref"] not in allowed:
        raise HTTPException(403, "배포가 허용된 빌드가 아닙니다.")
    return claims


@contextmanager
def repository_access(name: str, access: str):
    repository = f"{OWNER}/{name}"
    with GithubIntegration(auth=app_auth(), timeout=10) as app:
        install = app.get_repo_installation(OWNER, name)
        token = installation_token(app, install.id, repository, {"contents": access})
    with Github(auth=Auth.Token(token), timeout=12) as git:
        yield git.get_repo(repository)


def update_value(text: str, field: str, value: str) -> str:
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    node = root
    keys = field.split(".")
    for key in keys:
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("배포 필드 상위 값이 매핑이 아닙니다.")
        children = [
            v
            for k, v in node.value
            if k.value == key and k.end_mark.index <= v.start_mark.index
        ]
        if len(children) != 1:
            raise ValueError("배포 필드를 하나로 결정할 수 없습니다.")
        node = children[0]
    if not isinstance(node, yaml.ScalarNode):
        raise ValueError("배포 태그가 스칼라가 아닙니다.")
    stamp = r"(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})$"
    current = re.search(stamp, node.value)
    incoming = re.search(stamp, value)
    if node.value == value:
        return text
    if current and incoming and current[1] >= incoming[1]:
        raise HTTPException(
            422, "이미 배포된 이미지보다 새로운 빌드 태그가 필요합니다."
        )
    start, end = node.start_mark.index, node.end_mark.index
    expected = yaml.safe_load(text)
    parent = expected
    for key in keys[:-1]:
        parent = parent[key]
    parent[keys[-1]] = value
    updated = text[:start] + json.dumps(value) + text[end:]
    if yaml.safe_load(updated) != expected:
        raise ValueError("배포 태그 외 값이 변경됩니다.")
    return updated


def read(repo, path, revision):
    f = repo.get_contents(path, ref=revision)
    if isinstance(f, list) or f.type != "file":
        raise ValueError("배포 대상이 파일이 아닙니다.")
    return f.decoded_content.decode("utf-8")


def release_branch(source, helm, branch, claims, build):
    head = helm.get_branch(branch).commit.sha
    files = {}
    for path in dict.fromkeys(build.files):
        if "templates" in path.split("/") or path.rsplit("/", 1)[-1] in {
            "Chart.yaml",
            "Chart.yml",
        }:
            raise HTTPException(422, "Helm 값 파일만 변경할 수 있습니다.")
        original = read(helm, path, head)
        updated = update_value(original, build.field, build.tag)
        if updated != original:
            files[path] = updated
    if source.get_branch(claims["ref"].split("/")[-1]).commit.sha != claims["sha"]:
        return "superseded"
    return commit_files(
        helm, branch, head, files, f"Deploy {source.name} at {claims['sha'][:12]}"
    )


def commit_files(
    repo, branch: str, head: str, files: dict[str, str], message: str, *, body: str = ""
) -> str:
    if not files:
        return "already-processed"
    args = {
        "branch": {"repositoryNameWithOwner": repo.full_name, "branchName": branch},
        "expectedHeadOid": head,
        "message": {"headline": message},
        "fileChanges": {
            "additions": [
                {"path": path, "contents": base64.b64encode(content.encode()).decode()}
                for path, content in files.items()
            ]
        },
    }
    if body:
        args["message"]["body"] = body
    try:
        _, data = repo.requester.graphql_query(COMMIT, {"input": args})
    except GithubException as error:
        if repo.get_branch(branch).commit.sha != head:
            raise HTTPException(409, "대상 브랜치가 갱신되었습니다.") from error
        raise
    return data["data"]["createCommitOnBranch"]["commit"]["oid"]


def promote(token: str, body: bytes, build: Build) -> dict:
    claims = identify(token, body)
    if claims["job_workflow_ref"] != SHARED + "main":
        with repository_access("tmn-gh-actions", "read") as shared:
            path = ".github/workflows/build_v2.yml"
            if (
                shared.get_contents(path, ref=claims["job_workflow_sha"]).sha
                != shared.get_contents(path, ref="main").sha
            ):
                raise HTTPException(
                    403, "검증된 공용 빌드와 실행된 워크플로가 다릅니다."
                )
    with repository_access(claims["repository"].split("/")[1], "read") as source:
        if str(source.id) != claims["repository_id"]:
            raise HTTPException(403, "소스 저장소 ID가 일치하지 않습니다.")
        with repository_access(build.helm_repository, "write") as helm:
            return {
                ref: release_branch(source, helm, ref, claims, build)
                for ref in dict.fromkeys(build.branches)
            }


def bearer_token(authorization: str) -> str:
    match = re.fullmatch(r"Bearer ([A-Za-z0-9_.-]{20,16000})", authorization)
    if not match:
        raise HTTPException(401, "GitHub Actions 빌드 서명이 필요합니다.")
    return match[1]


@router.post("/github/helm-promotion")
async def receive_build(
    request: Request, build: Build, authorization: str = Header("")
):
    token = bearer_token(authorization)
    body = await request.body()
    if len(body) > 8192:
        raise HTTPException(413, "빌드 요청이 너무 큽니다.")
    return await asyncio.to_thread(promote, token, body, build)
