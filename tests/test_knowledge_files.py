import io
import json
import os
import unicodedata
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.knowledge import ingest_message_event
from scripts.index_knowledge_files import PENDING, process
from service.db import connect
from service.extract_file import clean_hwp, extract
from service.knowledge.attachments import (
    Attachment,
    Reading,
    clean_transcription,
    download,
    notion_files,
    read_file,
    slack_files,
)
from service.knowledge.ingest import build_thread_row, upsert_item
from service.knowledge.notion import build_page_row, refresh_attachment
from service.knowledge.register import disable_source, upsert_source
from service.notion_markdown import page_to_markdown

SLACK_FILE = {
    "mode": "hosted",
    "id": "F1",
    "url_private_download": "https://files.slack.com/files-pri/F1/report.txt",
    "name": "report.txt",
}
NOTION_FILE = {
    "type": "file",
    "file": {
        "url": "https://prod-files-secure.s3.us-west-2.amazonaws.com/a/report.txt?signature=secret"
    },
}


def test_slack_hosted_only():
    entries = [
        SLACK_FILE,
        SLACK_FILE,
        dict(SLACK_FILE, mode="tombstone", id="F2"),
        dict(SLACK_FILE, is_external=True, id="F3"),
    ]
    assert slack_files([{"files": entries}, {"text": ""}]) == [
        Attachment("report.txt", SLACK_FILE["url_private_download"], True, "F1")
    ]


def test_notion_nested_block_and_property():
    client = Mock()
    parent = {
        "id": "toggle",
        "type": "toggle",
        "toggle": {"rich_text": []},
        "has_children": True,
    }
    block = {
        "id": "block",
        "type": "file",
        "file": dict(NOTION_FILE, caption=[]),
        "has_children": False,
    }
    child = {"id": "child", "type": "child_page", "has_children": True}
    client.blocks.children.list.side_effect = [
        {"results": [parent, child], "has_more": False},
        {"results": [block], "has_more": False},
    ]
    captured = []
    markdown = page_to_markdown(client, "page", file_blocks=captured)
    assert "secret" not in markdown
    assert captured == [block]
    page = {
        "properties": {
            "files": {
                "files": [
                    dict(
                        NOTION_FILE,
                        name="회의록.pdf",
                        file={"url": "https://a.amazonaws.com/id/notes.pdf"},
                    ),
                    {"type": "external", "external": {"url": "https://example.com"}},
                ]
            }
        }
    }
    assert [f.name for f in notion_files(page, captured)] == [
        "회의록.pdf",
        "report.txt",
    ]
    client.blocks.retrieve.return_value = dict(block, archived=True)
    assert (
        refresh_attachment(
            client, {"id": "page"}, notion_files({}, captured)[0].key, "block"
        )
        is None
    )


@pytest.mark.parametrize(
    ("host", "slack"),
    [
        ("files.slack.com.other.org", True),
        ("example.com", False),
        ("files.slack.com@other.org", True),
    ],
)
def test_untrusted_hosts_never_receive_tokens(host, slack):
    with patch("requests.get") as get, pytest.raises(ValueError, match="invalid"):
        download(Attachment("file.txt", f"https://{host}/file.txt", slack))
    get.assert_not_called()


def test_file_failure_does_not_drop_sibling(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "bot")
    with patch("requests.get") as get:
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.headers = {}
        response.iter_content.return_value = ["기술협상".encode()]
        with pytest.raises(ValueError, match="invalid"):
            read_file(
                Attachment("bad.txt", "https://example.com"),
                Mock(),
                check_active=Mock(),
            )
        results = [
            read_file(file, Mock(), check_active=Mock())
            for file in [
                *slack_files([{"files": [SLACK_FILE]}]),
                Attachment("movie.mp4", ""),
            ]
        ]
    assert results[0].raw_text == "기술협상"
    assert [result.state for result in results] == [
        "indexed",
        "name_only",
    ]
    assert get.call_args.kwargs["headers"]["Authorization"] == "Bearer bot"
    assert not get.call_args.kwargs["allow_redirects"]


def test_archive_and_legacy_korean_encoding():
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w") as archive:
        archive.writestr("회의/안내.txt", "장소 변경".encode("cp949"))
        archive.writestr("broken.pdf", b"bad")
    result = extract(blob.getvalue(), ".zip")
    assert "회의/안내.txt" in result.text
    assert "장소 변경" in result.text
    assert "broken.pdf" in result.text
    assert result.partial
    assert "FileDataError" not in result.text


@pytest.mark.parametrize("suffix", [".docx", ".pptx", ".xlsx"])
def test_office(suffix):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation

    output = io.BytesIO()
    if suffix == ".docx":
        doc = Document()
        doc.add_paragraph("과업지시서")
    elif suffix == ".pptx":
        doc = Presentation()
        slide = doc.slides.add_slide(doc.slide_layouts[0])
        slide.notes_slide.notes_text_frame.text = "과업지시서"
    else:
        doc = Workbook()
        doc.active["A1"] = "과업지시서"
    doc.save(output)
    assert "과업지시서" in extract(output.getvalue(), suffix).text


async def test_edited_reply_refreshes_full_thread():
    client = AsyncMock()
    client.conversations_replies.side_effect = [
        {"messages": [{"ts": "1.0"}], "response_metadata": {"next_cursor": "next"}},
        {"messages": [{"ts": "2.0", "files": [SLACK_FILE]}]},
    ]
    event = {
        "subtype": "message_changed",
        "channel_type": "channel",
        "channel": "C",
        "message": {"thread_ts": "1.0", "ts": "2.0"},
    }
    with patch("app.knowledge._resolve_data_source_id", return_value=1), patch(
        "app.knowledge.slack_users_list", AsyncMock(return_value={"members": []})
    ), patch("app.knowledge._upsert_item") as save:
        await ingest_message_event(client, {"event": event})
    assert client.conversations_replies.await_args.kwargs == {
        "channel": "C",
        "ts": "1.0",
        "cursor": "next",
    }
    assert "report.txt" in save.call_args.args[0]["raw"]


@pytest.fixture
def db():
    dsn = os.environ.get("KNOWLEDGE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("KNOWLEDGE_TEST_DATABASE_URL")
    with connect(dsn) as conn:
        source = Path("migrations/knowledge/001_init.sql").read_text(encoding="utf8")
        for name in ("data_source", "item", "token_df"):
            definition = source.split(f"CREATE TABLE {name} (")[1].split("\n);")[0]
            conn.execute(f"CREATE TEMP TABLE {name} ({definition}\n)")
        migration = Path("migrations/knowledge/009_file_items.sql").read_text(
            encoding="utf8"
        )
        conn.execute(migration.split("CREATE INDEX item_title_lower_bigm")[0])
        conn.execute(
            Path("migrations/knowledge/010_simplify_item.sql").read_text(
                encoding="utf8"
            )
        )
        yield conn


def test_parent_lifecycle_and_stale_job(db):
    source = upsert_source(db, "slack", "C", "공개")
    message = {"ts": "1.0", "files": [SLACK_FILE]}
    row = build_thread_row(source, "C", [message], "team.slack.com", {})
    upsert_item(db, row)
    item = next_job(db)
    with patch(
        "service.knowledge.attachments.download", return_value="협상장소".encode()
    ):
        assert process(db, Mock(), item, Mock())
        assert next_job(db) is None
        assert (
            db.execute(
                "SELECT count(*) AS n FROM item WHERE raw_text LIKE '%협상장소%'"
            ).fetchone()["n"]
            == 1
        )
        disable_source(db, "slack", "C")
        assert not process(db, Mock(), item, Mock())
        assert next_job(db) is None
        saved = db.execute("SELECT * FROM item").fetchone()
        assert saved["raw_text"] == row["raw_text"]
        upsert_source(db, "slack", "C", "공개")
        pending = next_job(db)
        db.commit()
        upsert_item(
            db,
            build_thread_row(
                source,
                "C",
                [{"ts": "1.0", "text": "changed"}],
                "team.slack.com",
                {},
            ),
        )
        assert not process(db, Mock(), pending, Mock())
        assert (
            "협상장소"
            not in db.execute("SELECT raw_text FROM item").fetchone()["raw_text"]
        )


def test_notion_property_retry_and_disabled_root(db):
    source = upsert_source(db, "notion", "page", "회의록")
    page = {
        "id": "page",
        "url": "https://www.notion.so/page",
        "created_time": "2026-01-01T00:00:00Z",
        "last_edited_time": "2026-01-01T00:00:00Z",
        "properties": {"자료": {"files": [NOTION_FILE]}},
    }
    row = build_page_row(source, page, "", {})
    assert "signature" not in row["raw"]
    upsert_item(db, row)
    client = Mock()
    client.pages.retrieve.return_value = page
    with patch("service.knowledge.attachments.download", side_effect=ValueError):
        assert process(db, client, next_job(db), Mock())
    assert next_job(db) is None
    db.execute("UPDATE item SET metadata = jsonb_set(metadata,'{retry_at}', '0')")
    with patch(
        "service.knowledge.attachments.download", return_value="현장 면담".encode()
    ):
        assert process(db, client, next_job(db), Mock())
    child = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
    assert child["title"] == "report.txt"
    assert child["raw_text"] == "현장 면담"
    assert "signature" not in str(child)
    assert child["url"] == page["url"]
    assert client.pages.retrieve.call_count == 2
    disable_source(db, "notion", "page")
    upsert_source(db, "notion", "page", "회의록")
    assert next_job(db) is None
    assert (
        db.execute("SELECT raw_text FROM item").fetchone()["raw_text"]
        == row["raw_text"]
    )


async def test_deleted_thread_does_not_reload_attachments():
    client = AsyncMock()
    event = {
        "subtype": "message_deleted",
        "deleted_ts": "1.0",
        "channel_type": "channel",
        "channel": "C",
    }
    with patch("app.knowledge._resolve_data_source_id", return_value=5), patch(
        "app.knowledge._remove_thread"
    ) as remove:
        await ingest_message_event(client, {"event": event})
    remove.assert_called_once_with(5, "C", "1.0")
    client.conversations_replies.assert_not_called()


def test_file_text_layers_and_rename(db):
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 50), "Native-RFP-1024")
        pdf = doc.tobytes()
    source = upsert_source(db, "slack", "C", "공개")
    message = {
        "ts": "1.0",
        "text": "회의",
        "files": [
            dict(
                SLACK_FILE, name="회의.pdf", permalink="https://team.slack.com/files/F1"
            )
        ],
    }
    row = build_thread_row(source, "C", [message], "team.slack.com", {})
    parent = upsert_item(db, row)["id"]
    luna = Mock()
    luna.responses.create.return_value = Mock(
        status="completed", output=[], output_text="기술협상장소"
    )
    with patch("service.knowledge.attachments.download", return_value=pdf) as get:
        assert process(db, Mock(), next_job(db), luna)
        child = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
        for term in ("native-rfp", "기술협상"):
            result = db.execute(
                """
                SELECT * FROM item WHERE lower(raw_text) LIKE %s OR lower(llm_text) LIKE %s
                """,
                (f"%{term}%", f"%{term}%"),
            ).fetchall()
            assert [r["id"] for r in result] == [child["id"]]
        assert child["parent_id"] == parent
        assert child["url"] == message["files"][0]["permalink"]
        assert child["raw_text"] == "Native-RFP-1024"
        assert child["llm_text"] == "기술협상장소"
        assert (
            db.execute("SELECT raw_text FROM item WHERE id=%s", (parent,)).fetchone()[
                "raw_text"
            ]
            == row["raw_text"]
        )
        assert next_job(db) is None
        upsert_item(db, row)
        assert next_job(db) is None
        message["files"][0]["name"] = unicodedata.normalize("NFD", "수정.pdf")
        upsert_item(db, build_thread_row(source, "C", [message], "team.slack.com", {}))
        assert next_job(db) is None
        renamed = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
        assert renamed["title"] == "수정.pdf"
        assert renamed["llm_text"] == child["llm_text"]
        get.assert_called_once()
        luna.responses.create.assert_called_once()
        args = luna.responses.create.call_args.kwargs
        assert args["model"] == "gpt-6-luna"
        assert not args["store"]
        assert "Native-RFP" in args["input"][0]["content"][0]["text"]
        assert args["input"][0]["content"][1]["image_url"].startswith(
            "data:image/png;base64,"
        )


def test_shared_file_removed_only_from_edited_thread_and_cascade(db):
    source = upsert_source(db, "slack", "C", "공개")
    parents = []
    with patch("service.knowledge.attachments.download", return_value=b"shared"):
        for ts in ["1.0", "2.0"]:
            message = {"ts": ts, "files": [SLACK_FILE, SLACK_FILE]}
            row = build_thread_row(source, "C", [message], "team.slack.com", {})
            parents.append(upsert_item(db, row)["id"])
            assert process(db, Mock(), next_job(db), Mock())
    assert (
        db.execute("SELECT count(*) AS n FROM item WHERE type='file'").fetchone()["n"]
        == 2
    )
    upsert_item(
        db, build_thread_row(source, "C", [{"ts": "1.0"}], "team.slack.com", {})
    )
    assert db.execute("SELECT parent_id FROM item WHERE type='file'").fetchall() == [
        {"parent_id": parents[1]}
    ]
    db.execute("DELETE FROM item WHERE id=%s", (parents[1],))
    assert db.execute("SELECT id FROM item").fetchall() == [{"id": parents[0]}]


def test_incomplete_luna_preserves_native_and_office_image():
    from docx import Document
    from PIL import Image

    img = io.BytesIO()
    Image.new("RGB", (18, 18), "white").save(img, "PNG")
    doc = Document()
    doc.add_paragraph("원문")
    doc.add_picture(img)
    output = io.BytesIO()
    doc.save(output)
    client = Mock()
    client.responses.create.return_value = Mock(status="incomplete")
    with patch(
        "service.knowledge.attachments.download", return_value=output.getvalue()
    ):
        result = read_file(Attachment("a.docx", ""), client, check_active=Mock())
    assert result.raw_text == "원문"
    assert result.llm_text is None
    assert result.error == "ValueError"
    client.responses.create.assert_called_once()


def test_luna_resumes_after_batch_and_failure(db):
    import pymupdf

    with pymupdf.open() as doc:
        for i in range(7):
            doc.new_page().insert_text((10, 30), f"page {i}")
        pdf = doc.tobytes()
    source = upsert_source(db, "slack", "C", "공개")
    message = {"ts": "1.0", "files": [dict(SLACK_FILE, name="long.pdf")]}
    upsert_item(db, build_thread_row(source, "C", [message], "team.slack.com", {}))
    luna = Mock()
    responses = [
        Mock(status="completed", output=[], output_text=str(n)) for n in range(7)
    ]
    responses.insert(6, Mock(status="incomplete"))
    luna.responses.create.side_effect = responses
    with patch("service.knowledge.attachments.download", return_value=pdf):
        for n in (5, 6, 7):
            assert process(db, Mock(), next_job(db), luna)
            saved = db.execute(
                "SELECT llm_text, metadata FROM item WHERE type='file'"
            ).fetchone()
            assert saved["metadata"]["pages"] == n
            assert saved["llm_text"] == "\n".join(map(str, range(n)))
            if n == 6:
                assert next_job(db) is None
                db.execute(
                    "UPDATE item SET metadata=jsonb_set(metadata,'{retry_at}','0') WHERE type='file'"
                )
    assert luna.responses.create.call_count == 8
    assert next_job(db) is None


def slack_parent(db, *names):
    source = upsert_source(db, "slack", "C", "공개")
    message = {
        "ts": "1.0",
        "files": [dict(SLACK_FILE, id=name, name=name) for name in names],
    }
    row = build_thread_row(source, "C", [message], "team.slack.com", {})
    upsert_item(db, row)
    return row


def next_job(db):
    return db.execute(PENDING).fetchone()


@pytest.fixture
def locked_pdf():
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page().insert_text((40, 50), "protected")
        return doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="reader"
        )


@pytest.mark.parametrize("resume", [False, True])
def test_password_required_stops_scheduled_retries(db, locked_pdf, resume):
    slack_parent(db, "locked.pdf")
    if resume:
        db.execute("""
            UPDATE item SET raw_text='old', llm_text='old',
                metadata='{"file_state":"luna","pages":5,"model":"previous","partial":true}'
            WHERE type='file'
            """)
    luna = Mock()
    with patch(
        "service.knowledge.attachments.download",
        side_effect=[TimeoutError(), locked_pdf],
    ):
        assert process(db, Mock(), next_job(db), luna)
        assert next_job(db) is None
        db.execute(
            "UPDATE item SET metadata=jsonb_set(metadata,'{retry_at}','0') WHERE type='file'"
        )
        assert process(db, Mock(), next_job(db), luna)
    assert next_job(db) is None
    row = db.execute(
        "SELECT title, raw_text, llm_text, metadata FROM item WHERE type='file'"
    ).fetchone()
    assert row["title"] == "locked.pdf"
    assert row["raw_text"] == ""
    assert row["llm_text"] is None
    assert row["metadata"] == {"file_state": "password_required", "pages": 0}
    luna.responses.create.assert_not_called()


def test_file_backoff_survives_sibling_batches_and_parent_edits(db):
    row = slack_parent(db, "broken.pdf", "long.pdf")
    attempts = []

    def read(file, client, *, check_active, previous):
        check_active()
        if file.name == "broken.pdf":
            attempts.append(file.name)
            raise ValueError("broken")
        pages = (previous.pages if previous else 0) + 5
        return Reading("luna" if pages < 30 else "indexed", "original", "ocr", pages)

    with patch("scripts.index_knowledge_files.read_file", side_effect=read):
        while job := next_job(db):
            assert process(db, Mock(), job, Mock())
            assert len(attempts) <= 1
        assert attempts == ["broken.pdf"]
        for n in range(2, 5):
            upsert_item(db, row)
            assert next_job(db) is None
            db.execute(
                "UPDATE item SET metadata=metadata-'retry_at' WHERE title='broken.pdf'"
            )
            assert process(db, Mock(), next_job(db), Mock())
            assert len(attempts) == n
        upsert_item(db, row)
        assert next_job(db) is None
        assert (
            db.execute(
                "SELECT metadata->>'file_state' AS state FROM item WHERE title='broken.pdf'"
            ).fetchone()["state"]
            == "failed"
        )


@pytest.mark.parametrize("event", ["reply", "disable", "remove"])
def test_mid_read_parent_change(db, event):
    import pymupdf

    with pymupdf.open() as doc:
        for i in range(2):
            doc.new_page().insert_text((30, 50), f"Page {i}")
        pdf = doc.tobytes()
    row = slack_parent(db, "a.pdf", "b.pdf")
    jobs = db.execute(PENDING).fetchall()
    luna = Mock()

    def response(**kwargs):
        if luna.responses.create.call_count == 1:
            if event == "disable":
                disable_source(db, "slack", "C")
            elif event == "remove":
                slack_parent(db)
            else:
                upsert_item(
                    db,
                    dict(
                        row,
                        raw_text="reply",
                    ),
                )
        return Mock(status="completed", output=[], output_text="text")

    luna.responses.create.side_effect = response
    with patch("service.knowledge.attachments.download", return_value=pdf) as get:
        for job in jobs:
            assert process(db, Mock(), job, luna) == (event == "reply")
        assert get.call_count == (2 if event == "reply" else 1)
        assert luna.responses.create.call_count == (4 if event == "reply" else 1)
        assert next_job(db) is None


@pytest.mark.parametrize("event", ["moved", "replaced", "new_root", "nested"])
def test_notion_refresh_checks_ownership_and_version(db, event):
    source = upsert_source(db, "notion", "page", "회의록")
    page = {
        "id": "page",
        "url": "https://www.notion.so/page",
        "created_time": "2026-01-01T00:00:00Z",
        "last_edited_time": "2026-01-01T00:00:00Z",
        "properties": {},
    }
    block = {
        "id": "b",
        "type": "file",
        "file": NOTION_FILE,
        "parent": {"type": "block_id", "block_id": "toggle"},
    }
    upsert_item(
        db, build_page_row(source, page, "", {}, files=notion_files(page, [block]))
    )
    client = Mock()
    if event == "new_root":
        page["parent"] = {"type": "page_id", "page_id": "other"}
    client.pages.retrieve.side_effect = lambda page_id: (
        page if page_id == "page" else {"id": page_id}
    )
    if event == "replaced":
        block["file"] = dict(
            NOTION_FILE, file={"url": "https://a.amazonaws.com/replaced.txt"}
        )
    toggle = {
        "id": "toggle",
        "parent": {
            "type": "page_id",
            "page_id": "other" if event == "moved" else "page",
        },
    }
    client.blocks.retrieve.side_effect = [block, toggle]
    with patch("service.knowledge.attachments.download", return_value=b"ok") as get:
        assert process(db, client, next_job(db), Mock())
        assert get.call_count == int(event == "nested")
        assert bool(db.execute("SELECT id FROM item WHERE type='file'").fetchone()) == (
            event == "nested"
        )


def test_pptx_nested_group_text():
    from pptx import Presentation
    from pptx.util import Inches

    doc = Presentation()
    slide = doc.slides.add_slide(doc.slide_layouts[6])
    group = slide.shapes.add_group_shape().shapes.add_group_shape()
    group.shapes.add_textbox(Inches(1), Inches(1), Inches(2), Inches(2)).text = (
        "KERIS 기술협상장소"
    )
    out = io.BytesIO()
    doc.save(out)
    assert "KERIS 기술협상장소" in extract(out.getvalue(), ".pptx").text


def test_resubscribe_discovers_files_once(db):
    slack_parent(db, "old.txt")
    disable_source(db, "slack", "C")
    upsert_source(db, "slack", "C", "공개")
    assert process(db, Mock(), next_job(db), Mock())
    with patch("service.knowledge.attachments.download", return_value=b"old text"):
        assert process(db, Mock(), next_job(db), Mock())
    assert next_job(db) is None
    assert (
        db.execute("SELECT raw_text FROM item WHERE type='file'").fetchone()["raw_text"]
        == "old text"
    )


def test_unreadable_members_do_not_block_images_in_archive(locked_pdf):
    from PIL import Image

    png = io.BytesIO()
    Image.new("RGB", (25, 25), "white").save(png, "PNG")
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("first.png", png.getvalue())
        archive.writestr("broken.pdf", b"bad")
        archive.writestr("locked.pdf", locked_pdf)
        archive.writestr("last.png", png.getvalue())
    luna = Mock()
    luna.responses.create.side_effect = [
        Mock(status="completed", output=[], output_text=text)
        for text in ("first", "last")
    ]
    with patch("service.knowledge.attachments.download", return_value=data.getvalue()):
        result = read_file(Attachment("package.zip", ""), luna, check_active=Mock())
    assert result.state == "partial"
    assert result.llm_text == "first\nlast"


def test_stale_event_does_not_recreate_disabled_file(db):
    row = slack_parent(db, "report.txt")
    disable_source(db, "slack", "C")
    upsert_item(db, row)
    assert not db.execute("SELECT id FROM item WHERE type='file'").fetchall()
    assert next_job(db) is None
    upsert_source(db, "slack", "C", "공개")
    assert process(db, Mock(), next_job(db), Mock())
    assert next_job(db) is not None


def test_truncation_persists_across_luna_batches():
    from service.extract_file import MAX_CHARS, Extraction

    previous = Reading("luna", "a" * MAX_CHARS, pages=5, truncated=True)
    with patch("service.knowledge.attachments.download", return_value=b"pdf"), patch(
        "service.knowledge.attachments.parse", return_value=Extraction()
    ) as parse:
        result = read_file(
            Attachment("book.pdf", ""), Mock(), check_active=Mock(), previous=previous
        )
    assert result.state == "truncated"
    parse.assert_called_once()


def test_hwp_controls_keep_visible_text_and_tabs():
    raw = (
        "\x02捤獥\0\0\0\0\x02공고 제2024-117호\t\0\0\0\0\0\0\t교과서\x1e한글\n\x0b漠杳"
    )
    assert clean_hwp(raw) == "공고 제2024-117호\t교과서 한글"
    assert clean_hwp("漠杳    \x0b보안 서약서\x0b氠瑢\0\0\0\0") == "보안 서약서"
    assert clean_hwp("漢字 2025\n총액 300,000,000원") == "漢字 2025\n총액 300,000,000원"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ("원본 문자층\n\n2026. 12. 14.\n원본 문자층\n교육", "2026. 12. 14.\n\n교육"),
        ("원본 문자층", ""),
        ("??", ""),
        ("→", ""),
        ("0", "0"),
        ("A+#", "A+#"),
        ("원본 문자층 검토", "원본 문자층 검토"),
        (unicodedata.normalize("NFD", "성립"), "성립"),
    ],
)
def test_clean_transcription(response, expected):
    assert clean_transcription(response) == expected


def test_image_omits_empty_prompt_and_ignores_noise():
    from PIL import Image

    data = io.BytesIO()
    Image.new("RGB", (8, 8)).save(data, "PNG")
    luna = Mock()
    luna.responses.create.return_value = Mock(
        status="completed", output=[], output_text="??"
    )
    with patch("service.knowledge.attachments.download", return_value=data.getvalue()):
        result = read_file(Attachment("x.png", ""), luna, check_active=Mock())
    assert result.state == "empty"
    assert not result.llm_text
    content = luna.responses.create.call_args.kwargs["input"][0]["content"]
    assert [part["type"] for part in content] == ["input_image"]


def test_archive_names_and_searchable_content():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("font.ttf", b"unsupported")
        z.writestr("__MACOSX/._ghost.html", b"junk")
    with patch("service.knowledge.attachments.download", return_value=data.getvalue()):
        result = read_file(Attachment("x.zip", ""), Mock(), check_active=Mock())
    assert result.raw_text == "font.ttf"
    assert result.state == "name_only"
    with zipfile.ZipFile(data, "a") as z:
        z.writestr("file.html", "<p>책이음 연계</p><script>ignore</script>")
        z.writestr("file.svg", "<svg><text>교과서</text></svg>")
        z.writestr("file.sql", "SELECT 123")
    with patch("service.knowledge.attachments.download", return_value=data.getvalue()):
        result = read_file(Attachment("x.zip", ""), Mock(), check_active=Mock())
    assert result.state == "partial"
    assert "책이음 연계" in result.raw_text
    assert "교과서" in result.raw_text
    assert "SELECT 123" in result.raw_text
    assert "ignore" not in result.raw_text


@pytest.mark.parametrize("ocr", ["", "완료"])
def test_archive_resumes_with_or_without_ocr(ocr):
    from service.extract_file import Extraction

    prior = Reading("luna", "image.png", ocr or None, pages=5, names_only=True)
    previous = Reading.resume(
        {
            "raw_text": prior.raw_text,
            "llm_text": prior.llm_text,
            "metadata": prior.metadata(),
        }
    )
    with patch("service.knowledge.attachments.download", return_value=b"zip"), patch(
        "service.knowledge.attachments.parse", return_value=Extraction()
    ):
        result = read_file(
            Attachment("batch.zip", ""), Mock(), check_active=Mock(), previous=previous
        )
    assert result.state == ("indexed" if ocr else "name_only")
    assert "names_only" not in result.metadata()


def test_archive_omission_survives_resume():
    from service.extract_file import Extraction

    previous = Reading(
        "luna",
        "scan.png",
        pages=5,
        partial=True,
        names_only=True,
        omissions={"1": "content_filter"},
    )
    with patch("service.knowledge.attachments.download", return_value=b"zip"), patch(
        "service.knowledge.attachments.parse", return_value=Extraction()
    ):
        result = read_file(
            Attachment("batch.zip", ""), Mock(), check_active=Mock(), previous=previous
        )
    assert result.state == "partial"
    assert result.omissions == previous.omissions


def test_parser_protocol_separates_stdout_diagnostics():
    import subprocess
    import sys

    script = """
import runpy,sys,os
from unittest.mock import patch
def noisy(*args):
    os.write(1,b'diagnostic')
    print('diagnostic')
    return 'native'
sys.argv=['extract_file','.hwpx']
with patch('gethwp.read_hwpx',noisy):
    runpy.run_module('service.extract_file',run_name='__main__')
"""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("payload", "x")
    result = subprocess.run(
        [sys.executable, "-c", script],
        input=data.getvalue(),
        capture_output=True,
        check=True,
    )
    assert b"diagnostic" in result.stderr
    assert json.loads(result.stdout)["text"] == "native"


def test_missing_slack_file_does_not_follow_redirect(db, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "token")
    slack_parent(db, "missing.pdf")
    with patch("requests.get") as get:
        response = get.return_value.__enter__.return_value
        response.status_code = 302
        response.headers = {"Location": "https://other.example/secret"}
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"ok": False, "error": "file_not_found"}
        assert process(db, Mock(), next_job(db), Mock())
    assert [call.args[0] for call in get.call_args_list] == [
        SLACK_FILE["url_private_download"],
        "https://slack.com/api/files.info",
    ]
    assert not any(call.kwargs["allow_redirects"] for call in get.call_args_list)
    assert next_job(db) is None
    assert db.execute("SELECT metadata FROM item WHERE type='file'").fetchone()[
        "metadata"
    ] == {"file_state": "unavailable", "error": "file_not_found"}


def test_unreadable_synced_block_preserves_siblings():
    import httpx
    from notion_client.errors import APIErrorCode, APIResponseError

    client = Mock()
    synced = {
        "id": "copy",
        "type": "synced_block",
        "has_children": True,
        "synced_block": {"synced_from": {"block_id": "missing"}},
    }
    file = {"id": "asset", "type": "file", "file": NOTION_FILE}
    missing = APIResponseError(
        httpx.Response(404), "missing", APIErrorCode.ObjectNotFound
    )
    client.blocks.children.list.side_effect = [{"results": [synced, file]}, missing]
    blocks = []
    page_to_markdown(client, "root", file_blocks=blocks)
    assert blocks == [file]
    client.blocks.children.list.side_effect = missing
    with pytest.raises(APIResponseError):
        page_to_markdown(client, "root", file_blocks=[])


def test_page_errors_do_not_erase_text_or_block_later_pages():
    import pymupdf

    with pymupdf.open() as doc:
        for n in range(3):
            doc.new_page().insert_text((50, 50), f"native-{n}")
        pdf = doc.tobytes()
    luna = Mock()
    luna.responses.create.side_effect = [
        Mock(
            status="incomplete",
            output=[],
            incomplete_details=Mock(reason="content_filter"),
        ),
        Mock(
            status="incomplete",
            output=[],
            incomplete_details=Mock(reason="max_output_tokens"),
        ),
        *(
            Mock(status="completed", output=[], output_text=text)
            for text in ["top", "bottom", "last"]
        ),
    ]
    with patch("service.knowledge.attachments.download", return_value=pdf):
        result = read_file(Attachment("a.pdf", ""), luna, check_active=Mock())
    assert result.state == "partial"
    assert result.pages == 3
    assert result.raw_text == "native-0\nnative-1\nnative-2"
    assert result.llm_text == "top\nbottom\nlast"
    assert result.metadata()["omissions"] == {"1": "content_filter"}
    assert luna.responses.create.call_count == 5


@pytest.mark.parametrize(("stage", "pages"), [("extract", 0), ("luna", 6)])
def test_progress_resets_failure_count(db, stage, pages):
    slack_parent(db, "large.pdf")
    metadata = {"file_state": stage, "attempt": 3}
    if stage == "luna":
        metadata["pages"] = 5
    db.execute(
        "UPDATE item SET metadata=%s::jsonb WHERE type='file'", (json.dumps(metadata),)
    )
    with patch(
        "scripts.index_knowledge_files.read_file",
        return_value=Reading(
            "luna", "native", "read" if pages else None, pages, "TimeoutError"
        ),
    ):
        assert process(db, Mock(), next_job(db), Mock())
    metadata = db.execute("SELECT metadata FROM item WHERE type='file'").fetchone()[
        "metadata"
    ]
    assert metadata["file_state"] == "luna"
    assert metadata["attempt"] == 1
    assert metadata["pages"] == pages
    assert "retry_at" in metadata


def test_split_image_preserves_readable_half():
    from PIL import Image

    raw = io.BytesIO()
    Image.new("RGB", (128, 24), "white").save(raw, "PNG")
    limit = Mock(
        status="incomplete",
        output=[],
        incomplete_details=Mock(reason="max_output_tokens"),
    )
    client = Mock()
    client.responses.create.side_effect = [
        limit,
        limit,
        Mock(status="completed", output=[], output_text="right"),
    ]
    with patch("service.knowledge.attachments.download", return_value=raw.getvalue()):
        result = read_file(Attachment("wide.png", ""), client, check_active=Mock())
    assert result.state == "partial"
    assert result.llm_text == "right"
    assert result.metadata()["omissions"] == {"1": "max_output_tokens"}
    assert client.responses.create.call_count == 3
