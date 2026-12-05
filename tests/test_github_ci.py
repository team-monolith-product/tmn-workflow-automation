import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import github_ci as ci


@pytest.fixture
def issuance(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = int(time.time())
    source = "team-monolith-product/game"
    target = "team-monolith-product/charts"
    workflow = f"{source}/.github/workflows/build.yml@refs/heads/main"
    reusable = (
        "team-monolith-product/shared/.github/workflows/image.yml@refs/heads/main"
    )
    claims = dict(
        iss=ci.ISSUER,
        aud=ci.AUDIENCE,
        sub="repo:" + source + ":ref:refs/heads/main",
        iat=now,
        nbf=now,
        exp=now + 60,
        repository=source,
        repository_owner_id=ci.OWNER_ID,
        repository_id="21",
        ref="refs/heads/main",
        workflow_ref=workflow,
        job_workflow_ref=reusable,
        event_name="push",
    )
    grant = dict(
        target=target,
        target_id=22,
        permissions={"contents": "write"},
        events=["push"],
        repository_id="21",
        workflow_ref=workflow,
        job_workflow_ref=reusable,
    )
    monkeypatch.setenv("GITHUB_CI_GRANTS", json.dumps([grant]))
    monkeypatch.setattr(
        ci.KEYS,
        "get_signing_key_from_jwt",
        lambda _: SimpleNamespace(key=key.public_key()),
    )
    app = MagicMock()
    app.get_repo_installation.return_value.id = 100
    app.requester.requestJsonAndCheck.return_value = (
        {},
        {"token": "installation-token"},
    )
    monkeypatch.setattr(ci, "app_auth", Mock())
    monkeypatch.setattr(
        ci, "GithubIntegration", lambda **_: MagicMock(__enter__=lambda _: app)
    )
    api = FastAPI()
    api.include_router(ci.router)

    def call(**overrides):
        signed = jwt.encode({**claims, **overrides}, key, algorithm="RS256")
        with TestClient(api) as client:
            return client.post(
                "/github/ci-token",
                json={"repository": target},
                headers={"Authorization": "Bearer " + signed},
            )

    return call, app, claims, grant


def test_limits_issued_token_to_one_configured_repository(issuance):
    call, app, _, _ = issuance
    response = call()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"token": "installation-token"}
    app.requester.requestJsonAndCheck.assert_called_once_with(
        "POST",
        "/app/installations/100/access_tokens",
        input={"repository_ids": [22], "permissions": {"contents": "write"}},
    )


@pytest.mark.parametrize(
    "overrides,status",
    [
        ({"aud": "elsewhere"}, 401),
        ({"iss": "https://example.com"}, 401),
        ({"exp": 1}, 401),
        ({"repository_id": "999"}, 403),
        ({"repository_owner_id": "999"}, 403),
        ({"job_workflow_ref": "different"}, 403),
        ({"workflow_ref": "different"}, 403),
        ({"ref": "refs/pull/1/merge"}, 403),
        ({"event_name": "pull_request_target"}, 403),
    ],
)
def test_rejects_untrusted_identity_before_minting(issuance, overrides, status):
    call, app, _, _ = issuance
    assert call(**overrides).status_code == status
    app.requester.requestJsonAndCheck.assert_not_called()


def test_checks_authority_cannot_be_granted(issuance):
    _, _, claims, grant = issuance
    with pytest.raises(HTTPException) as exc:
        ci.select_grant(
            claims, grant["target"], [{**grant, "permissions": {"checks": "write"}}]
        )
    assert exc.value.status_code == 503
