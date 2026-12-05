import io
import zipfile
from unittest.mock import Mock

import pytest
from PIL import Image

from service import pr_security_review as security
from service.review_binary import binary_change


def archive(name, data):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as output:
        output.writestr(name, data)
    return stream.getvalue()


def test_archive_members_are_reviewed_without_extraction():
    before = archive("../member.policy", "scope = team")
    after = archive("../member.policy", "scope = guests")
    diff = binary_change(before, after)
    assert "-scope = team" in diff and "+scope = guests" in diff


def test_prefixed_archive_and_embedded_unknown_are_incomplete():
    blob = archive("member", bytes(range(128)))
    with pytest.raises(security.ReviewUnavailable):
        binary_change(b"", b"extra prefix" + blob)
    with pytest.raises(security.ReviewUnavailable):
        binary_change(b"", blob)


def test_image_uses_content_and_rejects_trailing_bytes():
    stream = io.BytesIO()
    Image.new("RGB", (4, 3)).save(stream, format="PNG")
    data = stream.getvalue()
    assert '"PNG"' in binary_change(b"", data)
    with pytest.raises(security.ReviewUnavailable):
        binary_change(b"", data + b"extra")


def test_opaque_analysis_is_repeated_for_each_request(monkeypatch):
    budget = Mock()
    model = Mock(
        return_value=security.BinaryInspection(
            encoding_and_evidence="unrecognized",
            effective_change="undecodable",
            interpretable=False,
        )
    )
    monkeypatch.setattr(security, "model_call", model)
    for _ in range(2):
        with pytest.raises(security.ReviewUnavailable):
            security.inspect_binary(b"", b"\0\x01\x02", budget)
    assert model.call_count == 2
    assert "000102" in model.call_args.args[1]


def test_pdf_object_text_reaches_review():
    import pymupdf

    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((40, 40), "review this value")
        data = document.tobytes()
    result = binary_change(b"", data)
    assert "PDF objects" in result and b"review this value".hex() in result
