import asyncio
import json
import os
import re

import jwt
from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import JSONResponse
from github import GithubIntegration
from pydantic import BaseModel, Field

from app.github_deploy import app_auth

router = APIRouter()
ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "https://wfa.codle.io/github/ci-token"
KEYS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=5)
OWNER = "team-monolith-product"
OWNER_ID = "93132774"


class TokenRequest(BaseModel):
    repository: str = Field(
        pattern=r"^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$", max_length=180
    )


def select_grant(claims: dict, target: str, grants: list[dict]) -> dict:
    caller = claims["repository"]
    ref = claims["ref"]
    workflow = claims["workflow_ref"]
    if (
        claims["repository_owner_id"] != OWNER_ID
        or not caller.startswith(OWNER + "/")
        or ref not in {"refs/heads/main", "refs/heads/develop"}
        or not workflow.startswith(caller + "/.github/workflows/")
        or not workflow.endswith("@" + ref)
    ):
        raise HTTPException(403, "허용되지 않은 CI 실행입니다.")
    for grant in grants:
        if (
            grant["repository_id"] == claims["repository_id"]
            and grant["workflow_ref"] == workflow
            and grant["job_workflow_ref"] == claims.get("job_workflow_ref", workflow)
            and claims["event_name"] in grant["events"]
            and grant["target"] == target
        ):
            perms = grant["permissions"]
            if not perms or any(
                key not in {"contents", "pull_requests"}
                or value not in {"read", "write"}
                for key, value in perms.items()
            ):
                raise HTTPException(503, "CI 권한 구성이 올바르지 않습니다.")
            return grant
    raise HTTPException(403, "이 워크플로에는 대상 저장소 권한이 없습니다.")


def exchange(identity: str, target: str) -> str:
    try:
        signing_key = KEYS.get_signing_key_from_jwt(identity)
        claims = jwt.decode(
            identity,
            signing_key.key,
            algorithms=["RS256"],
            issuer=ISSUER,
            audience=AUDIENCE,
            options={
                "require": [
                    "exp",
                    "iat",
                    "nbf",
                    "sub",
                    "repository_id",
                    "repository_owner_id",
                    "repository",
                    "ref",
                    "workflow_ref",
                    "event_name",
                ]
            },
        )
    except jwt.PyJWKClientConnectionError as error:
        raise HTTPException(503, "GitHub 서명 키를 확인할 수 없습니다.") from error
    except jwt.PyJWTError as error:
        raise HTTPException(
            401, "유효한 GitHub Actions 자격 증명이 필요합니다."
        ) from error
    grant = select_grant(
        claims, target, json.loads(os.environ.get("GITHUB_CI_GRANTS", "[]"))
    )
    owner, name = target.split("/")
    with GithubIntegration(auth=app_auth(), timeout=10) as app:
        install = app.get_repo_installation(owner, name)
        _, result = app.requester.requestJsonAndCheck(
            "POST",
            f"/app/installations/{install.id}/access_tokens",
            input={
                "repository_ids": [grant["target_id"]],
                "permissions": grant["permissions"],
            },
        )
    return result["token"]


@router.post("/github/ci-token")
async def issue_ci_token(request: TokenRequest, authorization: str = Header("")):
    match = re.fullmatch(r"Bearer ([A-Za-z0-9_.-]{20,16000})", authorization)
    if not match:
        raise HTTPException(401, "GitHub Actions OIDC 토큰이 필요합니다.")
    token = await asyncio.to_thread(exchange, match[1], request.repository)
    return JSONResponse({"token": token}, headers={"Cache-Control": "no-store"})
