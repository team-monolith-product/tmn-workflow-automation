import io
import zipfile
from unittest.mock import patch

import pytest

from service.extract_file import PasswordRequired, extract, parse


def test_mislabeled_hwpx_inside_archive():
    hwpx = io.BytesIO()
    with zipfile.ZipFile(hwpx, "w") as archive:
        archive.writestr(
            "Contents/section0.xml", "<section><text>문서 본문</text></section>"
        )
    assert extract(hwpx.getvalue(), ".hwp").text == "문서 본문"
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("note.txt", "메모 내용")
        archive.writestr("bad.pdf", b"bad")
        archive.writestr("document.hwp", hwpx.getvalue())
    result = parse(bundle.getvalue(), ".zip")
    assert result.partial
    assert "메모 내용" in result.text
    assert "문서 본문" in result.text


def test_xlsx_invalid_style_and_dimension():
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active["A1"] = "첫째"
    workbook.active["C4"] = "마지막"
    raw = io.BytesIO()
    workbook.save(raw)
    broken = io.BytesIO()
    with zipfile.ZipFile(raw) as source, zipfile.ZipFile(broken, "w") as dest:
        for entry in source.filelist:
            body = source.read(entry).replace(b"A1:C4", b"A1")
            if entry.filename == "xl/styles.xml":
                body = body.replace(b'<family val="2"', b'<family val="16"')
            dest.writestr(entry.filename, body)
    assert "마지막" in extract(broken.getvalue(), ".xlsx").text


def test_office_encryption_marker():
    with patch("olefile.OleFileIO") as ole:
        ole.return_value.__enter__.return_value.exists.side_effect = {
            "EncryptedPackage",
            "EncryptionInfo",
        }.__contains__
        with pytest.raises(PasswordRequired):
            extract(bytes.fromhex("d0cf11e0a1b11ae1"), ".xlsx")


def test_archive_member_limit():
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        for n in range(5001):
            archive.writestr(f"{n}.txt", "x")
    assert parse(raw.getvalue(), ".zip").blocked == "too_large"
