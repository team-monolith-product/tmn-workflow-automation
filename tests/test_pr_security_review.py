import base64
import json
import subprocess
from unittest.mock import Mock, call

import pytest

from service import pr_security_review as security

REPOSITORY = "team-monolith-product/example"
BASE = "a" * 40
HEAD = "b" * 40
VAULT = f"{security.OPENAI_API}/vaults/vault_review"
SESSION = f"{security.AGENTS_API}/sess_review"
TOKEN = "read-only-test-token"


def response(status=200, **body):
    result = Mock(status_code=status)
    result.json.return_value = body
    return result


@pytest.mark.parametrize(
    ("verdict", "executed", "reported_head", "deploy"),
    [
        ("pass", True, HEAD, False),
        ("hold", True, HEAD, False),
        ("unavailable", True, HEAD, False),
        ("pass", False, HEAD, False),
        ("pass", True, BASE, False),
        ("pass", True, HEAD, True),
    ],
)
def test_review_uses_shell_and_scoped_credentials(
    monkeypatch, verdict, executed, reported_head, deploy
):
    summary = "The PR changes the authorization check."
    post = Mock(
        side_effect=[
            response(201, id="vault_review"),
            response(201),
            response(201),
            response(201, id="sess_review"),
        ]
    )
    delete = Mock(return_value=response())
    get = Mock(
        side_effect=[
            response(data=[{"id": "turn", "status": "completed"}]),
            response(
                has_more=False,
                data=[
                    {
                        "turn_id": "turn",
                        "status": "completed",
                        "type": "command_execution",
                        "exit_code": 0 if executed else 1,
                    },
                    {
                        "turn_id": "turn",
                        "status": "completed",
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "head_sha": reported_head,
                                        "verdict": verdict,
                                        "summary": summary,
                                    }
                                ),
                            }
                        ],
                    },
                ],
            ),
        ]
    )
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "get", get)
    monkeypatch.setattr(security.requests, "delete", delete)

    if executed and reported_head == HEAD:
        result = security.review_repository(
            REPOSITORY, 45, BASE, HEAD, TOKEN, deploy=deploy
        )
        assert result.verdict == verdict
        assert result.summary == summary
    else:
        with pytest.raises(security.ReviewUnavailable):
            security.review_repository(REPOSITORY, 45, BASE, HEAD, TOKEN, deploy=deploy)

    vault, gh, git, session = post.call_args_list
    assert vault.args == (f"{security.OPENAI_API}/vaults",)
    assert gh.args == git.args == (f"{VAULT}/credentials",)
    assert gh.kwargs["json"]["auth"] == {
        "type": "environment_variable",
        "secret_name": "GH_TOKEN",
        "secret_value": TOKEN,
        "networking": {"type": "limited", "allowed_hosts": ["api.github.com"]},
    }
    assert git.kwargs["json"]["auth"] == {
        "type": "environment_variable",
        "secret_name": "GITHUB_GIT_AUTHORIZATION",
        "secret_value": "Basic "
        + base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode(),
        "networking": {"type": "limited", "allowed_hosts": ["github.com"]},
    }

    assert session.args == (security.AGENTS_API,)
    payload = session.kwargs["json"]
    assert TOKEN not in json.dumps(payload)
    assert payload["vault_ids"] == ["vault_review"]
    assert payload["agent"]["tools"] == []
    commands = [{"command": security.GIT_SETUP}]
    if deploy:
        assert payload["agent"]["instructions"] == security.DEPLOY_INSTRUCTIONS
        commands.append(
            {
                "command": security.deployment_git_setup(
                    f"https://github.com/{REPOSITORY}.git", 45, BASE, HEAD
                ),
            }
        )
    else:
        assert payload["agent"]["instructions"] == security.INSTRUCTIONS
    assert payload["environment"] == {
        "type": "openai_hosted",
        "container_size": "small",
        "network": {"access": "enabled"},
        "packages": {"system": ["gh"]},
        "setup_commands": commands,
    }
    assert json.loads(payload["input"]) == {
        "pull_request": f"https://github.com/{REPOSITORY}/pull/45",
        "base_sha": BASE,
        "head_sha": HEAD,
    }
    assert delete.call_args_list == [
        call(SESSION, headers=session.kwargs["headers"], timeout=30),
        call(VAULT, headers=session.kwargs["headers"], timeout=30),
    ]


@pytest.mark.parametrize("scenario", ["diverged", "conflict", "head_changed"])
def test_deploy_patch_matches_the_merge_against_develop(
    tmp_path, monkeypatch, scenario
):
    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=origin,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    git("init", "--initial-branch=main")
    (origin / "fixture.py").write_text("fixture = 'initial'\n")
    git("add", ".")
    git("commit", "-m", "Initial")

    git("switch", "-c", "develop")
    (origin / "store_review.py").write_text("store_review_guard = True\n")
    if scenario == "conflict":
        (origin / "fixture.py").write_text("fixture = 'develop'\n")
    git("add", ".")
    git("commit", "-m", "DEV-only change")
    base = git("rev-parse", "HEAD")

    git("switch", "-c", "feature", "main")
    (origin / "fixture.py").write_text("fixture = 'e2e'\n")
    git("commit", "-am", "E2E fixture change")
    head = git("rev-parse", "HEAD")
    git(
        "update-ref",
        "refs/pull/45/head",
        "main" if scenario == "head_changed" else head,
    )
    review_dir = tmp_path / "deploy review"
    monkeypatch.setattr(security, "DEPLOY_REVIEW_DIR", str(review_dir))

    command = security.deployment_git_setup(str(origin), 45, base, head)
    result = subprocess.run(
        ["sh", "-c", command], capture_output=True, text=True, check=False
    )
    patch = review_dir / "deploy.patch"

    if scenario == "diverged":
        assert result.returncode == 0, result.stderr
        git("switch", "develop")
        git("merge", "--no-ff", "--no-edit", head)
        assert patch.read_text().strip() == git("diff", base, "HEAD")
    else:
        assert result.returncode != 0
        assert not patch.exists()


def test_session_creation_rejection_removes_vault(monkeypatch):
    denied = response(400)
    denied.raise_for_status.side_effect = security.requests.HTTPError("denied")
    post = Mock(
        side_effect=[
            response(201, id="vault_review"),
            response(201),
            response(201),
            denied,
        ]
    )
    delete = Mock(return_value=response())
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-key")
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "delete", delete)

    with pytest.raises(security.requests.HTTPError):
        security.review_repository(REPOSITORY, 45, BASE, HEAD, TOKEN)

    delete.assert_called_once_with(
        VAULT, headers=post.call_args.kwargs["headers"], timeout=30
    )
