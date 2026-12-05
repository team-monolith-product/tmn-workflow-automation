import base64
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from github import UnknownObjectException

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
    image = "registry.example/game"
    files = {
        "policy": json.dumps(
            [{"file": "game/prd.yaml", "field": "image.tag", "image": image}]
        ),
        "game/prd.yaml": "image:\n  tag: old\n  policy: Always\n",
    }

    def read(path, ref):
        assert ref == "b" * 40
        if path not in files:
            raise UnknownObjectException(404, {}, {})
        return SimpleNamespace(type="file", decoded_content=files[path].encode())

    helm.get_contents.side_effect = read
    build = hp.Build(
        helm_repository="service-helm",
        tag="version",
        digest="sha256:" + "e" * 64,
        images=[image + ":version"],
    )

    def run():
        return hp.release_branch(source, helm, "main", "policy", "state", claims, build)

    return run, source, helm, build, files


def test_commit_contains_only_owner_selected_tag_and_sequence(release):
    run, _, helm, build, _ = release
    assert run() == "new-head"
    _, variables = helm.requester.graphql_query.call_args.args
    args = variables["input"]
    assert args["expectedHeadOid"] == "b" * 40
    data = {
        f["path"]: base64.b64decode(f["contents"]).decode()
        for f in args["fileChanges"]["additions"]
    }
    assert set(data) == {"game/prd.yaml", "state"}
    assert (
        data["game/prd.yaml"]
        == f'image:\n  tag: "version@{build.digest}"\n  policy: Always\n'
    )
    assert json.loads(data["state"])["sequence"] == [8, 1]


@pytest.mark.parametrize(
    "case",
    [
        "source-moved",
        "retry",
        "old-run",
        "wrong-image",
        "missing-policy",
        "another-digest",
    ],
)
def test_rejects_or_skips_without_writing(release, case):
    run, source, helm, build, files = release
    if case == "source-moved":
        source.get_branch.return_value.commit.sha = "c" * 40
    elif case == "wrong-image":
        build.images = ["other:tag"]
    elif case == "missing-policy":
        del files["policy"]
    else:
        files["state"] = json.dumps(
            {
                "sequence": [9 if case == "old-run" else 8, 1],
                "digest": "other" if case == "another-digest" else build.digest,
            }
        )
    if case in {"source-moved", "retry", "old-run"}:
        assert run() in {"already-processed", "superseded"}
    else:
        with pytest.raises(HTTPException):
            run()
    helm.requester.graphql_query.assert_not_called()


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


def test_development_target_is_not_published_to_another_branch(release):
    run, _, helm, _, files = release
    policy = json.loads(files["policy"])
    policy[0]["branches"] = ["develop"]
    files["policy"] = json.dumps(policy)
    assert run() == "not-configured"
    helm.requester.graphql_query.assert_not_called()
