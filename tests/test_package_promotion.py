from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import package_promotion as pp


@pytest.fixture
def release(monkeypatch):
    repo = "team-monolith-product/jce-theme-light-jlext"
    claims = dict(
        event_name="push",
        repository=repo,
        repository_id="7",
        ref="refs/heads/develop",
        sha="a" * 40,
        job_workflow_sha="a" * 40,
        job_workflow_ref=f"{repo}/.github/workflows/upload-package.yml@refs/heads/develop",
    )
    source = MagicMock()
    source.id = 7
    source.get_branch.return_value.commit = SimpleNamespace(
        sha="b" * 40, parents=[SimpleNamespace(sha=claims["sha"])]
    )
    hub, lite = MagicMock(), MagicMock()
    repos = {
        "jce-theme-light-jlext": source,
        "jce-js-dockerfile": hub,
        "jce-jupyter-lite": lite,
    }
    files = {
        "package.json": '{"version":"1.2.3-b4"}',
        "jupyterlab4/requirements-dev-server.txt": "jcetheme_light==1.2.3b3\n",
        "requirements-dev-extensions.txt": "jcetheme-light==1.2.3b3\n",
    }
    monkeypatch.setattr(pp, "verify_actions_token", lambda *args: claims)
    monkeypatch.setattr(
        pp, "repository_access", lambda name, access: nullcontext(repos[name])
    )
    monkeypatch.setattr(pp, "read", lambda repo, path, head: files[path])
    return claims, repos, files


def test_retry_after_partial_publish_skips_updated_destination(release, monkeypatch):
    _, repos, files = release
    writes = []

    def commit(repo, branch, head, updates, message):
        assert branch == "develop"
        if repo is repos["jce-jupyter-lite"] and len(writes) == 1:
            writes.append("conflict")
            raise HTTPException(409)
        if updates:
            writes.extend(updates.values())
            files.update(updates)

    monkeypatch.setattr(pp, "commit_files", commit)
    with pytest.raises(HTTPException) as error:
        pp.promote_package("token", "1.2.3b4")
    assert error.value.status_code == 409
    pp.promote_package("token", "1.2.3b4")
    assert writes == [
        "jcetheme_light==1.2.3b4\n",
        "conflict",
        "jcetheme-light==1.2.3b4\n",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"event_name": "pull_request"},
        {"job_workflow_ref": "another"},
        {"job_workflow_sha": "c" * 40},
        {"repository_id": "8"},
    ],
)
def test_rejects_untrusted_job(release, change):
    claims, _, _ = release
    claims.update(change)
    with pytest.raises(HTTPException) as error:
        pp.promote_package("token", "1.2.3b4")
    assert error.value.status_code == 403


def test_stale_version_is_not_published(release):
    with pytest.raises(HTTPException) as error:
        pp.promote_package("token", "1.2.3b3")
    assert error.value.status_code == 409


def test_main_only_accepts_the_published_commit(release, monkeypatch):
    claims, repos, files = release
    source = repos.pop("jce-theme-light-jlext")
    source.name = "tmn-stateless-hub"
    repos[source.name] = source
    repos["tmn-dockerfile"] = MagicMock()
    claims["ref"] = "refs/heads/main"
    claims["repository"] = "team-monolith-product/tmn-stateless-hub"
    claims["job_workflow_ref"] = (
        f"{claims['repository']}/.github/workflows/upload-package.yml@{claims['sha']}"
    )
    path = "stateless-hub/requirements-prd-server.txt"
    files["pyproject.toml"] = '[project]\nversion = "5.4.7"'
    files[path] = "jupyterhub==5.4.6\n"
    commit = MagicMock()
    monkeypatch.setattr(pp, "commit_files", commit)
    with pytest.raises(HTTPException) as error:
        pp.promote_package("token", "5.4.7")
    assert error.value.status_code == 409
    commit.assert_not_called()
    source.get_branch.return_value.commit.sha = claims["sha"]
    pp.promote_package("token", "5.4.7")
    commit.assert_called_once()
    assert commit.call_args.args[:2] == (repos["tmn-dockerfile"], "main")
    assert commit.call_args.args[3] == {path: "jupyterhub==5.4.7\n"}


def test_only_one_requirement_changes():
    text = "other==2\r\njcejlext==1.0.0  # keep\r\n"
    assert pp.update_pin(text, "jcejlext", "1.0.1") == text.replace("1.0.0", "1.0.1")
    with pytest.raises(HTTPException):
        pp.update_pin(text + text, "jcejlext", "1.0.1")


def test_rejects_invalid_version_before_authentication():
    app = FastAPI()
    app.include_router(pp.router)
    client = TestClient(app)
    assert client.post("/github/package-promotion/1.2.3%0Aother==1").status_code == 422
    assert client.post("/github/package-promotion/1.2.3").status_code == 401
