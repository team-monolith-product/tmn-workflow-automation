import json
import subprocess
from unittest.mock import Mock, call
from zipfile import ZipFile

import pytest

from service import pr_security_review as security
from service.pr_security_git import package_repository


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args]).rstrip()


def test_review_snapshot_contains_pinned_trees_and_no_remote(tmp_path):
    origin, loader, work = [tmp_path / name for name in ("origin", "loader", "work")]
    for path in (origin, loader, work):
        path.mkdir()
    git(origin, "init", "--quiet")
    git(origin, "config", "user.name", "Test")
    git(origin, "config", "user.email", "test@example.com")
    git(origin, "config", "uploadpack.allowFilter", "true")

    (origin / "policy").write_text("Original policy\n")
    git(origin, "add", ".")
    git(origin, "commit", "--quiet", "-m", "Common ancestor")
    common = git(origin, "rev-parse", "HEAD").decode()

    (origin / "target-only").write_text("Target context\n")
    git(origin, "add", ".")
    git(origin, "commit", "--quiet", "-m", "Target advances")
    base = git(origin, "rev-parse", "HEAD").decode()

    git(origin, "checkout", "--quiet", "--detach", common)
    (origin / "check.ai").write_bytes(b"%PDF-\0 test attachment")
    git(origin, "add", ".")
    git(origin, "commit", "--quiet", "-m", "Add artwork")
    head = git(origin, "rev-parse", "HEAD").decode()

    git(loader, "init", "--bare", "--quiet")
    git(loader, "remote", "add", "origin", origin.as_uri())
    git(loader, "config", "remote.origin.promisor", "true")
    git(loader, "config", "remote.origin.partialclonefilter", "blob:none")
    archive, merge_base = package_repository(
        lambda *args: git(loader, *args), base, head, work
    )

    assert merge_base == common
    unpacked = tmp_path / "sandbox"
    with ZipFile(archive) as bundle:
        bundle.extractall(unpacked)
    repository = unpacked / "repository.git"
    for ref, sha in (("base", base), ("merge-base", common), ("head", head)):
        assert git(repository, "rev-parse", f"refs/heads/{ref}").decode() == sha
    assert git(repository, "diff", "--name-only", merge_base, head) == b"check.ai"
    assert git(repository, "show", f"{head}:check.ai") == b"%PDF-\0 test attachment"
    assert git(repository, "show", f"{base}:target-only") == b"Target context"
    assert git(repository, "remote") == b""
    assert git(repository, "rev-parse", "--is-shallow-repository") == b"true"


@pytest.mark.parametrize(
    "status,executed,unresolved",
    [
        ("completed", True, False),
        ("completed", True, True),
        ("completed", False, False),
        ("failed", True, False),
    ],
)
def test_repository_inspection_requires_completed_sandbox_evidence(
    tmp_path, monkeypatch, status, executed, unresolved
):
    archive = tmp_path / "repository.zip"
    archive.write_bytes(b"Git snapshot")
    base, merge_base, head = "a" * 40, "b" * 40, "c" * 40
    budget = Mock()
    source = Mock()
    session_url = f"{security.AGENTS_API}/sess_review"
    response = Mock(status_code=200)
    response.json.return_value = {
        "id": "sess_review",
        "environment": {"id": "env_review"},
    }
    post = Mock(return_value=response)
    deleted = Mock(status_code=200)
    delete = Mock(return_value=deleted)
    usage = {"input_tokens": 1800, "output_tokens": 900}
    gap = security.InspectionGap(path="art.bin", reason="Unknown encoding")
    inspection = security.RepositoryInspection(
        evidence="Added artwork",
        unresolved=[gap] if unresolved else [],
        summary=(
            "The format could not be identified." if unresolved else "Reviewed artwork."
        ),
    )
    turn = {
        "id": "turn_review",
        "status": status,
        "usage": usage,
        "error": {"code": "session_budget_exceeded"} if status == "failed" else None,
    }
    results = [
        {
            "type": "message",
            "status": "completed",
            "turn_id": "turn_review",
            "role": "assistant",
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": inspection.model_dump_json()}],
        }
    ]
    command = {
        "type": "command_execution",
        "status": "completed",
        "turn_id": "turn_review" if executed else "other_turn",
        "exit_code": 0,
    }

    def reply(data):
        response = Mock()
        response.json.return_value = data
        return response

    get = Mock(
        side_effect=[
            reply({"status": "pending"}),
            reply({"status": "ready"}),
            reply({"data": [turn]}),
            reply({"data": results, "has_more": True, "last_id": "msg_final"}),
            reply({"data": [command], "has_more": False}),
        ]
    )
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(security.time, "sleep", Mock())
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "get", get)
    monkeypatch.setattr(security.requests, "delete", delete)

    monkeypatch.setattr(security, "ARCHIVE_UPLOAD_BLOCK_BYTES", 4)
    monkeypatch.setattr(security, "ARCHIVE_UPLOAD_BLOCKS_PER_FILE", 2)
    uploaded = []

    def upload(url, *, headers, data, files, timeout):
        assert url == f"{security.OPENAI_API}/files"
        assert data == {
            "purpose": "user_data",
            "expires_after[anchor]": "created_at",
            "expires_after[seconds]": "3600",
        }
        filename, stream, media_type = files["file"]
        assert filename == f"repository.zip.{len(uploaded):06d}"
        assert media_type == "application/octet-stream"
        uploaded.append(stream.read())
        return reply({"id": f"file-snapshot-{len(uploaded)}"})

    monkeypatch.setattr(security.httpx, "post", upload)
    if status == "completed" and executed and not unresolved:
        assert (
            security.inspect_repository(archive, base, merge_base, head, budget, source)
            == "Added artwork"
        )
    else:
        error = {
            "failed": "session_budget_exceeded",
            "completed": "art.bin — Unknown encoding" if unresolved else "실행 증거",
        }[status]
        with pytest.raises(security.ReviewUnavailable, match=error) as failure:
            security.inspect_repository(archive, base, merge_base, head, budget, source)
        if status == "completed" and executed and unresolved:
            assert failure.value.summary == inspection.summary

    assert uploaded == [b"Git snap", b"shot"]
    created, *attachments, submitted = post.call_args_list
    assert created.args == (security.AGENTS_API,)
    payload = created.kwargs["json"]
    assert payload["environment"] == {
        "type": "openai_hosted",
        "container_size": "small",
        "network": {"access": "disabled"},
    }
    assert payload["agent"]["service_tier"] == "flex"
    assert payload["agent"]["tools"] == security.REPOSITORY_TOOLS
    assert payload["spend_control"] == {"limit": security.SANDBOX_SESSION_CENTS}
    paths = [f"/workspace/repository.zip.{index:06d}" for index in range(2)]
    assert [item.kwargs["json"] for item in attachments] == [
        {"type": "file_id", "file_id": f"file-snapshot-{index + 1}", "path": path}
        for index, path in enumerate(paths)
    ]
    assert all(
        item.args == (f"{security.OPENAI_API}/agents/environments/env_review/files",)
        for item in attachments
    )
    assert submitted.args == (f"{session_url}/events",)
    message = submitted.kwargs["json"]["events"][0]["input"][0]
    assert json.loads(message["content"][0]["text"]) == {
        "archive": "/workspace/repository.zip",
        "archive_parts": paths,
        "base": base,
        "merge_base": merge_base,
        "head": head,
    }
    if status == "completed":
        assert get.call_args.kwargs["params"]["after"] == "msg_final"
    budget.reserve_session.assert_called_once()
    budget.settle_session.assert_called_once_with(
        budget.reserve_session.return_value, usage
    )
    headers = {"Authorization": "Bearer test-key"}
    assert post.call_args.kwargs["headers"] == {**headers, "OpenAI-Beta": "agents=v1"}
    assert delete.call_args_list == [
        call(session_url, headers={**headers, "OpenAI-Beta": "agents=v1"}, timeout=30),
        call(
            f"{security.OPENAI_API}/files/file-snapshot-1", headers=headers, timeout=30
        ),
        call(
            f"{security.OPENAI_API}/files/file-snapshot-2", headers=headers, timeout=30
        ),
    ]


def test_repository_turn_returns_each_tool_result_once(monkeypatch):
    session_url = f"{security.AGENTS_API}/sess_review"
    turn = {"id": "turn_review", "status": "in_progress"}
    action = {
        "type": "function_call",
        "turn_id": turn["id"],
        "call_id": "call_source",
        "name": "search_repository_code",
        "arguments": {"query": "all_activities_completed"},
    }
    waiting = {"status": "requires_action", "required_actions": [action]}
    done = {**turn, "status": "completed", "usage": {}}

    get = Mock(
        side_effect=[
            Mock(**{"json.return_value": {"data": [turn]}}),
            Mock(**{"json.return_value": waiting}),
            Mock(**{"json.return_value": {"data": [turn]}}),
            Mock(**{"json.return_value": waiting}),
            Mock(**{"json.return_value": {"data": [done]}}),
        ]
    )
    post = Mock()
    source = Mock()
    monkeypatch.setattr(security.requests, "get", get)
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.time, "sleep", Mock())

    assert security.wait_for_repository_turn(session_url, {}, source) == done
    source.tool_result.assert_called_once_with(action)
    post.assert_called_once_with(
        f"{session_url}/events",
        headers={},
        json={"events": [source.tool_result.return_value]},
        timeout=30,
    )
