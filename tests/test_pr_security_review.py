import base64
import json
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
    ("verdict", "executed", "reported_head"),
    [
        ("pass", True, HEAD),
        ("hold", True, HEAD),
        ("unavailable", True, HEAD),
        ("pass", False, HEAD),
        ("pass", True, BASE),
    ],
)
def test_review_uses_shell_and_scoped_credentials(
    monkeypatch, verdict, executed, reported_head
):
    budget = Mock()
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
            response(data=[{"id": "turn", "status": "completed", "usage": {}}]),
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
    monkeypatch.setattr(security, "ReviewBudget", lambda: budget)
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "get", get)
    monkeypatch.setattr(security.requests, "delete", delete)

    if executed and reported_head == HEAD:
        result = security.review_repository(REPOSITORY, 45, BASE, HEAD, TOKEN)
        assert result.verdict == verdict
        assert result.summary == summary
    else:
        with pytest.raises(security.ReviewUnavailable):
            security.review_repository(REPOSITORY, 45, BASE, HEAD, TOKEN)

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
    assert payload["environment"] == {
        "type": "openai_hosted",
        "container_size": "small",
        "network": {"access": "enabled"},
        "packages": {"system": ["gh"]},
        "setup_commands": [{"command": security.GIT_SETUP}],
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
    budget.settle_session.assert_called_once_with(
        budget.reserve_session.return_value, {}
    )


def test_session_creation_rejection_releases_budget_and_removes_vault(monkeypatch):
    budget = Mock()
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
    monkeypatch.setattr(security, "ReviewBudget", lambda: budget)
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "delete", delete)

    with pytest.raises(security.requests.HTTPError):
        security.review_repository(REPOSITORY, 45, BASE, HEAD, TOKEN)

    budget.release_session.assert_called_once_with(budget.reserve_session.return_value)
    delete.assert_called_once_with(
        VAULT, headers=post.call_args.kwargs["headers"], timeout=30
    )
