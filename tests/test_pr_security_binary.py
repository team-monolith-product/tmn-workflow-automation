import json
import zipfile
from unittest.mock import Mock

import pymupdf
import pytest

from service import pr_security_review as security
from service.pr_security_git import render_security_diff


@pytest.mark.parametrize(
    "status,interpretable",
    [("completed", True), ("completed", False), ("incomplete", True), (None, True)],
)
def test_binary_inspection_requires_completed_sandbox_evidence(
    monkeypatch, status, interpretable
):
    before, after = b"", b"\0" * 640_000
    budget = Mock()
    container = Mock()
    container.json.return_value = {"id": "cntr_locked"}
    upload = Mock()
    upload.json.return_value = {"path": "/mnt/data/binary-change.zip"}
    count = Mock()
    count.json.return_value = {"input_tokens": 100}
    completed = Mock(status_code=200)
    result = security.BinaryInspection(
        encoding_and_evidence="Parsed the binary",
        effective_change="Added an image",
        interpretable=interpretable,
    )
    output = [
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
    completed.json.return_value = {
        "status": "completed",
        "output": output,
        "usage": {},
    }
    post = Mock(side_effect=[container, upload, count, completed])
    delete = Mock()
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(security.requests, "post", post)
    monkeypatch.setattr(security.requests, "delete", delete)

    if status == "completed" and interpretable:
        assert "Added an image" in security.inspect_binary(before, after, budget)
    else:
        with pytest.raises(security.ReviewUnavailable):
            security.inspect_binary(before, after, budget)

    create_call, upload_call, count_call, review_call = post.call_args_list
    assert create_call.kwargs["json"] == {
        "name": "Terra binary review",
        "memory_limit": "1g",
    }
    filename, archive_data, media_type = upload_call.kwargs["files"]["file"]
    assert filename == "binary-change.zip" and media_type == "application/zip"
    with zipfile.ZipFile(archive_data) as uploaded:
        assert uploaded.read("before.bin") == before
        assert uploaded.read("after.bin") == after
    for call in (count_call, review_call):
        assert call.kwargs["json"]["tools"] == [
            {"type": "code_interpreter", "container": "cntr_locked"}
        ]
        assert call.kwargs["json"]["tool_choice"] == "required"
    assert (
        json.loads(review_call.kwargs["json"]["input"])["archive"]
        == upload.json()["path"]
    )
    budget.charge_sandbox.assert_called_once()
    budget.settle.assert_called_once()
    delete.assert_called_once()
    assert delete.call_args.args == (create_call.args[0] + "/cntr_locked",)


@pytest.mark.parametrize("change", ["add", "modify", "delete"])
def test_binary_change_enters_sandbox_review(monkeypatch, change):
    with pymupdf.open() as document:
        document.new_page()
        document.embfile_add("editing.vectorcraft", b"example document\0data")
        asset = document.tobytes()
    before_oid = "0" * 40 if change == "add" else "a" * 40
    after_oid = "0" * 40 if change == "delete" else "b" * 40
    blobs = {"a" * 40: b"\0original", "b" * 40: asset}
    patch = (
        "diff --git a/check.ai b/check.ai\n"
        f"index {before_oid}..{after_oid}\n"
        "Binary files a/check.ai and b/check.ai differ\n"
    ).encode()

    def git(*args, output=None):
        if args[0] == "diff":
            output.write(patch)
        elif args[:2] == ("cat-file", "-s"):
            return str(len(blobs[args[2]])).encode()
        else:
            assert args[:2] == ("cat-file", "blob")
            return blobs[args[2]]

    sandbox = Mock(return_value="Verified editing data\n")
    monkeypatch.setattr("service.pr_security_git.inspect_binary", sandbox)
    evidence = render_security_diff(git, "base", "head")
    assert "diff --git a/check.ai b/check.ai\n" in evidence
    assert "Verified editing data" in evidence
    assert sandbox.call_args.args[:2] == (
        blobs.get(before_oid, b""),
        blobs.get(after_oid, b""),
    )

    sandbox.side_effect = security.ReviewUnavailable("Incomplete")
    with pytest.raises(security.ReviewUnavailable, match="check.ai.*Incomplete"):
        render_security_diff(git, "base", "head")
