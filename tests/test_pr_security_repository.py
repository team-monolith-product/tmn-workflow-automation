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
    "status,first_complete,second_complete",
    [
        ("completed", True, None),
        ("completed", False, True),
        ("completed", False, False),
        ("incomplete", True, None),
        (None, True, None),
    ],
)
def test_repository_inspection_requires_completed_sandbox_evidence(
    tmp_path, monkeypatch, status, first_complete, second_complete
):
    archive = tmp_path / "repository.zip"
    archive.write_bytes(b"Git snapshot")
    base, merge_base, head = "a" * 40, "b" * 40, "c" * 40
    budget = Mock()
    container = Mock()
    container.json.return_value = {"id": "cntr_locked"}
    attachment = Mock()
    attachment.json.return_value = {"path": "/mnt/data/repository.zip"}
    count = Mock()
    count.json.return_value = {"input_tokens": 100}
    gap = security.InspectionGap(path="art.bin", reason="Unknown encoding")

    def reply(complete):
        result = security.RepositoryInspection(
            evidence="Added artwork", unresolved=[] if complete else [gap]
        )
        output = [
            {"type": "web_search_call", "status": "completed"},
            {
                "type": "message",
                "content": [{"type": "output_text", "text": result.model_dump_json()}],
            },
        ]
        if status is not None:
            output.insert(
                0,
                {
                    "type": "code_interpreter_call",
                    "status": status,
                    "container_id": "cntr_locked",
                },
            )
        response = Mock(status_code=200)
        response.json.return_value = {
            "status": "completed",
            "output": output,
            "usage": {},
        }
        return response

    responses = [container, attachment, count, reply(first_complete)]
    if second_complete is not None:
        responses.extend([count, reply(second_complete)])
    post = Mock(side_effect=responses)
    delete = Mock()
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "delete", delete)

    def upload(url, *, headers, data, files, timeout):
        assert url == f"{security.OPENAI_API}/files"
        assert data == {
            "purpose": "user_data",
            "expires_after[anchor]": "created_at",
            "expires_after[seconds]": "3600",
        }
        filename, stream, media_type = files["file"]
        assert filename == "repository.zip" and media_type == "application/zip"
        assert stream.read() == b"Git snapshot"
        response = Mock()
        response.json.return_value = {"id": "file-snapshot"}
        return response

    monkeypatch.setattr(security.httpx, "post", upload)
    if status == "completed" and (first_complete or second_complete):
        assert (
            security.inspect_repository(archive, base, merge_base, head, budget)
            == "Added artwork"
        )
    else:
        with pytest.raises(
            security.ReviewUnavailable,
            match="art.bin — Unknown encoding" if second_complete is False else None,
        ):
            security.inspect_repository(archive, base, merge_base, head, budget)

    create_call, attach_call, count_call, review_call, *retry_calls = (
        post.call_args_list
    )
    assert create_call.kwargs["json"] == {
        "name": "Terra repository review",
        "memory_limit": "1g",
    }
    container_url = f"{create_call.args[0]}/cntr_locked"
    assert attach_call.args == (f"{container_url}/files",)
    assert attach_call.kwargs["json"] == {"file_id": "file-snapshot"}
    for call in (count_call, review_call, *retry_calls):
        assert call.kwargs["json"]["tools"] == [
            {"type": "code_interpreter", "container": "cntr_locked"},
            {"type": "web_search"},
        ]
        assert call.kwargs["json"]["tool_choice"] == "required"
    assert json.loads(review_call.kwargs["json"]["input"]) == {
        "archive": "/mnt/data/repository.zip",
        "base": base,
        "merge_base": merge_base,
        "head": head,
    }
    if second_complete is not None:
        retry = retry_calls[-1].kwargs["json"]
        assert retry["reasoning"] == {"effort": "high"}
        assert json.loads(retry["input"])["prior_inspection"]["unresolved"] == [
            gap.model_dump()
        ]
    assert len(retry_calls) == (2 if second_complete is not None else 0)
    assert (
        review_call.kwargs["json"]["max_tool_calls"]
        == security.INVESTIGATION_TOOL_LIMIT
    )
    budget.charge_sandbox.assert_called_once()
    assert budget.settle.call_count == (2 if second_complete is not None else 1)
    for charge in budget.settle.call_args_list:
        assert charge.kwargs["tool_cost"] == security.WEB_SEARCH_NANODOLLARS
    headers = create_call.kwargs["headers"]
    assert delete.call_args_list == [
        call(container_url, headers=headers, timeout=30),
        call(f"{security.OPENAI_API}/files/file-snapshot", headers=headers, timeout=30),
    ]
