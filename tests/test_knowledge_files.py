import io
import os
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.knowledge import ingest_message_event
from scripts.index_knowledge_files import PENDING, process
from service.db import connect
from service.knowledge.attachments import (
    Attachment,
    current_notion_files,
    download,
    notion_files,
    read_file,
    slack_files,
)
from service.knowledge.extract_file import extract
from service.knowledge.ingest import build_thread_row, compute_content_hash, upsert_item
from service.knowledge.notion import build_page_row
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
    client.pages.retrieve.return_value = {"properties": {}}
    client.blocks.retrieve.return_value = dict(block, archived=True)
    assert (
        current_notion_files(
            client,
            {
                "raw": page,
                "external_id": "page",
                "metadata": {"file_blocks": ["block"]},
            },
        )
        == []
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
        results = [
            read_file(file)
            for file in [
                Attachment("bad.txt", "https://example.com"),
                *slack_files([{"files": [SLACK_FILE]}]),
                Attachment("movie.mp4", ""),
            ]
        ]
    assert results[1].raw_text == "기술협상"
    assert [result.state for result in results] == [
        "ValueError",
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
    assert "회의/안내.txt" in result
    assert "장소 변경" in result
    assert "broken.pdf" in result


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
    assert "과업지시서" in extract(output.getvalue(), suffix)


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
        for name in ("data_source", "item"):
            definition = source.split(f"CREATE TABLE {name} (")[1].split("\n);")[0]
            conn.execute(f"CREATE TEMP TABLE {name} ({definition}\n)")
        migration = Path("migrations/knowledge/009_file_items.sql").read_text(
            encoding="utf8"
        )
        conn.execute(migration.split("CREATE INDEX item_title_lower_bigm")[0])
        yield conn


def test_parent_lifecycle_and_stale_job(db):
    source = upsert_source(db, "slack", "C", "공개")
    message = {"ts": "1.0", "files": [SLACK_FILE]}
    row = build_thread_row(source, "C", [message], "team.slack.com", 900, {})
    upsert_item(db, row)
    item = db.execute(PENDING, {"luna": False}).fetchone()
    with patch(
        "service.knowledge.attachments.download", return_value="협상장소".encode()
    ):
        assert process(db, Mock(), item)
        assert db.execute(PENDING, {"luna": False}).fetchone() is None
        assert (
            db.execute(
                "SELECT count(*) AS n FROM item WHERE raw_text LIKE '%협상장소%'"
            ).fetchone()["n"]
            == 1
        )
        disable_source(db, "slack", "C")
        assert not process(db, Mock(), item)
        assert db.execute(PENDING, {"luna": False}).fetchone() is None
        saved = db.execute("SELECT * FROM item").fetchone()
        assert saved["raw_text"] == row["raw_text"]
        assert saved["content_hash"] == compute_content_hash(saved["raw_text"])
        upsert_source(db, "slack", "C", "공개")
        pending = db.execute(PENDING, {"luna": False}).fetchone()
        db.commit()
        upsert_item(
            db,
            build_thread_row(
                source,
                "C",
                [{"ts": "1.0", "text": "changed"}],
                "team.slack.com",
                900,
                {},
            ),
        )
        assert not process(db, Mock(), pending)
        assert (
            "협상장소"
            not in db.execute("SELECT raw_text FROM item").fetchone()["raw_text"]
        )


def test_notion_property_retry_and_disabled_root(db):
    source = upsert_source(db, "notion", "root", "회의록")
    page = {
        "id": "page",
        "url": "https://www.notion.so/page",
        "created_time": "2026-01-01T00:00:00Z",
        "last_edited_time": "2026-01-01T00:00:00Z",
        "properties": {"자료": {"files": [NOTION_FILE]}},
    }
    row = build_page_row(source, page, "", 900, {}, file_blocks=[])
    assert "signature" not in row["raw"]
    upsert_item(db, row)
    client = Mock()
    client.pages.retrieve.return_value = page
    with patch("service.knowledge.attachments.download", side_effect=ValueError):
        assert process(db, client, db.execute(PENDING, {"luna": False}).fetchone())
    assert db.execute(PENDING, {"luna": False}).fetchone() is None
    db.execute(
        "UPDATE item SET metadata = jsonb_set(metadata,'{file_index,retry_at}', '0')"
    )
    with patch(
        "service.knowledge.attachments.download", return_value="현장 면담".encode()
    ):
        assert process(db, client, db.execute(PENDING, {"luna": False}).fetchone())
    child = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
    assert child["title"] == "report.txt"
    assert child["raw_text"] == "현장 면담"
    assert "signature" not in str(child)
    assert child["url"] == page["url"]
    assert client.pages.retrieve.call_count == 2
    disable_source(db, "notion", "root")
    upsert_source(db, "notion", "root", "회의록")
    assert db.execute(PENDING, {"luna": False}).fetchone() is None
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


def test_file_text_layers_and_late_luna(db):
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
    row = build_thread_row(source, "C", [message], "team.slack.com", 900, {})
    parent = upsert_item(db, row)["id"]
    luna = Mock()
    luna.responses.create.return_value = Mock(
        status="completed", output=[], output_text="기술협상장소"
    )
    with patch("service.knowledge.attachments.download", return_value=pdf) as get:
        assert process(db, Mock(), db.execute(PENDING, {"luna": False}).fetchone())
        assert db.execute(PENDING, {"luna": False}).fetchone() is None
        before = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
        assert before["llm_text"] is None
        assert before["raw_text"] == "Native-RFP-1024"
        assert process(db, Mock(), db.execute(PENDING, {"luna": True}).fetchone(), luna)
        for term in ("native-rfp", "기술협상"):
            result = db.execute(
                """
                SELECT * FROM item WHERE lower(raw_text) LIKE %s OR lower(llm_text) LIKE %s
                """,
                (f"%{term}%", f"%{term}%"),
            ).fetchall()
            assert [r["id"] for r in result] == [before["id"]]
        child = result[0]
        assert child["parent_id"] == parent
        assert child["url"] == message["files"][0]["permalink"]
        assert child["distill_state"] == "skipped"
        assert child["raw_text"] == before["raw_text"]
        assert child["llm_text"] == "기술협상장소"
        assert (
            db.execute("SELECT raw_text FROM item WHERE id=%s", (parent,)).fetchone()[
                "raw_text"
            ]
            == row["raw_text"]
        )
        assert db.execute(PENDING, {"luna": True}).fetchone() is None
        upsert_item(db, row)
        assert process(db, Mock(), db.execute(PENDING, {"luna": True}).fetchone(), luna)
        message["files"][0]["name"] = "수정.pdf"
        upsert_item(
            db, build_thread_row(source, "C", [message], "team.slack.com", 900, {})
        )
        assert process(db, Mock(), db.execute(PENDING, {"luna": True}).fetchone(), luna)
        renamed = db.execute("SELECT * FROM item WHERE type='file'").fetchone()
        assert renamed["title"] == "수정.pdf"
        assert renamed["llm_text"] == child["llm_text"]
        assert get.call_count == 2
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
            row = build_thread_row(source, "C", [message], "team.slack.com", 900, {})
            parents.append(upsert_item(db, row)["id"])
            assert process(db, Mock(), db.execute(PENDING, {"luna": False}).fetchone())
    assert (
        db.execute("SELECT count(*) AS n FROM item WHERE type='file'").fetchone()["n"]
        == 2
    )
    upsert_item(
        db, build_thread_row(source, "C", [{"ts": "1.0"}], "team.slack.com", 900, {})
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
        result = read_file(Attachment("a.docx", ""), client)
    assert result.raw_text == "원문"
    assert result.llm_text is None
    assert result.luna_state == "ValueError"
    client.responses.create.assert_called_once()


def test_luna_resumes_after_batch_and_failure(db):
    import pymupdf

    with pymupdf.open() as doc:
        for i in range(7):
            doc.new_page().insert_text((10, 30), f"page {i}")
        pdf = doc.tobytes()
    source = upsert_source(db, "slack", "C", "공개")
    message = {"ts": "1.0", "files": [dict(SLACK_FILE, name="long.pdf")]}
    upsert_item(db, build_thread_row(source, "C", [message], "team.slack.com", 900, {}))
    luna = Mock()
    responses = [
        Mock(status="completed", output=[], output_text=str(n)) for n in range(7)
    ]
    responses.insert(6, Mock(status="incomplete"))
    luna.responses.create.side_effect = responses
    with patch("service.knowledge.attachments.download", return_value=pdf):
        for n in (5, 6, 7):
            assert process(
                db, Mock(), db.execute(PENDING, {"luna": True}).fetchone(), luna
            )
            saved = db.execute(
                "SELECT llm_text, metadata FROM item WHERE type='file'"
            ).fetchone()
            assert saved["metadata"]["pages"] == n
            assert saved["llm_text"] == "\n".join(map(str, range(n)))
            if n == 6:
                assert db.execute(PENDING, {"luna": True}).fetchone() is None
                db.execute(
                    "UPDATE item SET metadata=jsonb_set(metadata,'{file_index,retry_at}','0') WHERE type='slack_thread'"
                )
    assert luna.responses.create.call_count == 8
    assert db.execute(PENDING, {"luna": True}).fetchone() is None
