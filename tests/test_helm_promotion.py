import base64
import hashlib
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import ValidationError

from app import helm_promotion as hp


@pytest.fixture
def claims():
    return dict(
        iss=hp.ISSUER,
        aud=hp.AUDIENCE + "#" + hashlib.sha256(b"report").hexdigest(),
        exp=int(time.time()) + 60,
        iat=int(time.time()),
        nbf=int(time.time()),
        sub="repo:team-monolith-product/game:environment:helm-promotion",
        repository_owner_id="93132774",
        repository_id="123",
        repository="team-monolith-product/game",
        sha="a" * 40,
        ref="refs/heads/main",
        workflow_ref="team-monolith-product/game/.github/workflows/build.yml@refs/heads/main",
        event_name="push",
        environment="helm-promotion",
        job_workflow_sha="b" * 40,
        job_workflow_ref=hp.SHARED + "main",
        runner_environment="github-hosted",
        run_number="8",
        run_attempt="1",
    )


@pytest.mark.parametrize(
    "change",
    [
        {"event_name": "pull_request"},
        {"runner_environment": "self-hosted"},
        {"job_workflow_ref": hp.SHARED + "develop"},
        {"environment": "other"},
        {"ref": "refs/heads/feature"},
        {"workflow_ref": "arbitrary"},
        {"repository_owner_id": "999"},
        {"job_workflow_ref": "somewhere/else"},
        {"aud": hp.AUDIENCE},
        {"exp": 0},
        {},
    ],
)
def test_requires_immutable_report_from_promotion_job(monkeypatch, claims, change):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        hp.KEYS,
        "get_signing_key_from_jwt",
        lambda _: SimpleNamespace(key=key.public_key()),
    )
    token = jwt.encode({**claims, **change}, key, algorithm="RS256")
    if change:
        with pytest.raises(HTTPException):
            hp.identify(token, b"report")
    else:
        assert hp.identify(token, b"report")["sha"] == claims["sha"]
        with pytest.raises(HTTPException):
            hp.identify(token, b"changed report")


def test_repository_access_scopes_token_to_helm_repo(monkeypatch):
    app = MagicMock()
    request = app.requester.requestJsonAndCheck
    request.return_value = {}, {"token": "test"}
    monkeypatch.setattr(hp, "app_auth", lambda: None)
    monkeypatch.setattr(hp, "GithubIntegration", lambda **kw: nullcontext(app))
    with patch.object(hp.Github, "get_repo") as get_repo:
        with hp.repository_access("service-helm", "write"):
            get_repo.assert_called_once_with("team-monolith-product/service-helm")
    assert request.call_args.kwargs["input"] == {
        "repositories": ["service-helm"],
        "permissions": {"contents": "write"},
    }


@pytest.fixture
def release(claims):
    source = MagicMock()
    source.name = "game"
    source.get_branch.return_value.commit.sha = claims["sha"]
    helm = MagicMock()
    helm.full_name = "team-monolith-product/service-helm"
    helm.get_branch.return_value.commit.sha = "b" * 40
    helm.requester.graphql_query.return_value = (
        {},
        {"data": {"createCommitOnBranch": {"commit": {"oid": "new-head"}}}},
    )
    files = {"game/prd.yaml": "image:\n  tag: old\n  policy: Always\n"}

    def read(path, ref):
        assert ref == "b" * 40
        if path not in files:
            raise AssertionError("Unexpected Helm file read: " + path)
        return SimpleNamespace(type="file", decoded_content=files[path].encode())

    helm.get_contents.side_effect = read
    build = hp.Build(
        helm_repository="service-helm",
        tag="version",
        files=["game/prd.yaml"],
        field="image.tag",
        branches=["main"],
    )

    def run():
        return hp.release_branch(source, helm, "main", claims, build)

    return run, source, helm, build, files


def test_commit_changes_only_requested_image_tag(release):
    run, _, helm, _, _ = release
    assert run() == "new-head"
    _, variables = helm.requester.graphql_query.call_args.args
    args = variables["input"]
    assert args["expectedHeadOid"] == "b" * 40
    data = {
        f["path"]: base64.b64decode(f["contents"]).decode()
        for f in args["fileChanges"]["additions"]
    }
    assert set(data) == {"game/prd.yaml"}
    assert data["game/prd.yaml"] == 'image:\n  tag: "version"\n  policy: Always\n'


def test_stale_source_commit_is_not_published(release):
    run, source, helm, _, _ = release
    source.get_branch.return_value.commit.sha = "c" * 40
    assert run() == "superseded"
    helm.requester.graphql_query.assert_not_called()


def test_retry_keeps_identical_tag_without_new_commit(release):
    run, _, helm, build, files = release
    files["game/prd.yaml"] = f"image:\n  tag: {build.tag}\n"
    assert run() == "already-processed"
    helm.requester.graphql_query.assert_not_called()


@pytest.mark.parametrize("previous", ["2026-12-01T00-00-00", "2026-12-02T00-00-00"])
def test_older_or_ambiguous_build_does_not_overwrite_deployment(release, previous):
    run, _, helm, build, files = release
    build.tag = "2026-12-01T00-00-00"
    files["game/prd.yaml"] = f"image:\n  tag: worker-{previous}\n"
    with pytest.raises(HTTPException) as result:
        run()
    assert result.value.status_code == 422
    helm.requester.graphql_query.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("files", ["../other.yaml"]),
        ("files", [".github/workflows/release.yaml"]),
        ("field", "env.secret.tag"),
        ("field", "image.repository"),
        ("branches", ["other"]),
        ("files", []),
        ("helm_repository", "another-org/other-helm"),
    ],
)
def test_request_rejects_invalid_destination(release, key, value):
    _, _, _, build, _ = release
    with pytest.raises(ValidationError):
        hp.Build.model_validate({**build.model_dump(), key: value})


@pytest.mark.parametrize("path", ["game/templates/image.yaml", "game/Chart.yaml"])
def test_rejects_chart_templates_and_metadata(release, path):
    run, _, helm, build, _ = release
    build.files = [path]
    with pytest.raises(HTTPException):
        run()
    helm.get_contents.assert_not_called()


def test_yaml_alias_cannot_change_another_image_field():
    with pytest.raises((ValueError, hp.yaml.YAMLError)):
        hp.update_value(
            "other: &shared old\nimage:\n  tag: *shared\n", "image.tag", "new"
        )


def test_stale_helm_commit_can_be_retried(release):
    run, _, helm, _, _ = release
    helm.get_branch.side_effect = [
        SimpleNamespace(commit=SimpleNamespace(sha="b" * 40)),
        SimpleNamespace(commit=SimpleNamespace(sha="c" * 40)),
    ]
    helm.requester.graphql_query.side_effect = hp.GithubException(
        400, {"message": "head changed"}, {}
    )
    with pytest.raises(HTTPException) as result:
        run()
    assert result.value.status_code == 409
