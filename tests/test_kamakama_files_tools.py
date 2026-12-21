import asyncio
import io
from types import SimpleNamespace

import fitz
from openpyxl import Workbook

from app.tools import kamakama_tools as tools
from service.kamakama_bot import files


def make_pdf(pages: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def make_xlsx() -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.title = "Spend"
    sheet.append(["date", "vendor", "amount"])
    sheet.append(["2026-12-01", "cafe", 8800])
    sheet.append([None, None, None])
    sheet.append(["2026-12-02", "taxi", 12000])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


class FakeVision:
    def __init__(self):
        self.calls = []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        return SimpleNamespace(text=" 영수증 8,800원 ")


def test_pdf_text_has_page_numbers():
    text = files.to_text(
        make_pdf(["Receipt total 8800 won paid by card", "Page two content here"]),
        "a.pdf",
    )
    assert text.startswith("[1쪽]")
    assert "8800" in text
    assert "[2쪽]" in text


def test_xlsx_text_keeps_row_numbers():
    text = files.to_text(make_xlsx(), "spend.xlsx")
    assert "[시트 Spend]" in text
    assert "2행: 2026-12-01 | cafe | 8800" in text
    assert "4행: 2026-12-02 | taxi | 12000" in text
    assert "3행" not in text


def test_long_text_is_cut():
    text = files.to_text(("가" * (files.TEXT_LIMIT + 10)).encode(), "a.txt")
    assert text.endswith("(이하 10자 생략)")


def test_scanned_pdf_and_image_go_to_vision():
    vision = FakeVision()
    scanned = make_pdf(["", ""])
    assert files.to_text(scanned, "scan.pdf") is None
    result = asyncio.run(files.read_content(scanned, "scan.pdf", vision))
    assert result == "영수증 8,800원"
    blocks = vision.calls[0][0]["content"]
    assert [b["type"] for b in blocks] == ["text", "image_url", "image_url"]
    assert result.count("영수증") == 1
    assert blocks[1]["image_url"]["url"].startswith("data:image/png;base64,")

    png = fitz.open()
    png.new_page()
    image = png[0].get_pixmap().tobytes("png")
    asyncio.run(files.read_content(image, "photo.JPG", vision))
    assert vision.calls[1][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,"
    )


def test_unknown_format_is_reported():
    vision = FakeVision()
    assert asyncio.run(files.read_content(b"x", "a.zip", vision)) == (
        "(읽을 수 없는 형식이에요: a.zip)"
    )
    assert vision.calls == []


def test_build_query_escapes_quotes():
    assert tools.build_query(None, None, None) == "trashed = false"
    assert tools.build_query("동행's", "8,800", "FOLDER") == (
        "trashed = false and name contains '동행\\'s'"
        " and fullText contains '8,800' and 'FOLDER' in parents"
    )


def test_format_values_uses_sheet_rows():
    text = tools.format_values(
        [
            {
                "range": "'지출내역'!A5:C8",
                "values": [["a", "b"], [], ["", " "], ["c"]],
            }
        ]
    )
    assert text == "['지출내역'!A5:C8]\n5행: a | b\n8행: c"
    assert tools.format_values([{"range": "'지출내역'!A:C", "values": [["x"]]}]) == (
        "['지출내역'!A:C]\n1행: x"
    )


def test_drive_tools(monkeypatch):
    monkeypatch.setenv("KAMAKAMA_BUSINESS_DRIVE_ID", "DRIVE")
    calls = []

    def get_files(query, drive_id, page_size):
        calls.append((query, drive_id, page_size))
        return {
            "files": [
                {
                    "id": "F1",
                    "name": "# 정산 매뉴얼 등",
                    "mimeType": tools.FOLDER_MIME,
                    "modifiedTime": "2026-12-01T00:00:00Z",
                }
            ]
        }

    metas = {
        "DIR": {"name": "폴더", "mimeType": tools.FOLDER_MIME},
        "DOC": {
            "name": "규정",
            "mimeType": "application/vnd.google-apps.document",
            "webViewLink": "https://docs.google.com/x",
        },
        "BIG": {"name": "큰.pdf", "mimeType": "application/pdf", "size": "30000000"},
    }
    exports = []
    monkeypatch.setattr(tools.drive, "get_files", get_files)
    monkeypatch.setattr(tools.drive, "get_file", lambda file_id: metas[file_id])
    monkeypatch.setattr(
        tools.drive,
        "get_file_export",
        lambda file_id, mime: exports.append(mime) or "여비 규정 본문".encode(),
    )

    listed = asyncio.run(
        tools.search_drive_files.ainvoke({"name_contains": "정산", "limit": 500})
    )
    assert calls == [("trashed = false and name contains '정산'", "DRIVE", 100)]
    assert "F1 | # 정산 매뉴얼 등 | 폴더 | 2026-12-01" in listed

    assert "folder_id" in asyncio.run(tools.read_drive_file.ainvoke({"file_id": "DIR"}))
    doc = asyncio.run(tools.read_drive_file.ainvoke({"file_id": "DOC"}))
    assert exports == ["text/plain"]
    assert doc == "[규정] https://docs.google.com/x\n여비 규정 본문"
    assert "20MB" in asyncio.run(tools.read_drive_file.ainvoke({"file_id": "BIG"}))


def test_sheet_tools(monkeypatch):
    monkeypatch.setattr(
        tools.drive,
        "get_spreadsheet",
        lambda sid: {
            "properties": {"title": "동행 정산"},
            "sheets": [
                {
                    "properties": {
                        "title": "지출내역",
                        "gridProperties": {"rowCount": 500, "columnCount": 15},
                    }
                }
            ],
        },
    )
    monkeypatch.setattr(
        tools.drive,
        "get_values_batch",
        lambda sid, ranges: {
            "valueRanges": [{"range": "'지출내역'!A2:B3", "values": [["1", "2"]]}]
        },
    )
    assert asyncio.run(tools.get_sheet_tabs.ainvoke({"spreadsheet_id": "S"})) == (
        "동행 정산\n- 지출내역 (500행 15열)"
    )
    assert asyncio.run(
        tools.read_sheet.ainvoke({"spreadsheet_id": "S", "ranges": ["x"]})
    ) == ("['지출내역'!A2:B3]\n2행: 1 | 2")


def make_mixed_pdf() -> bytes:
    doc = fitz.open()
    long_page = doc.new_page()
    long_page.insert_textbox(
        fitz.Rect(40, 40, 560, 800), "Travel rule article text. " * 40
    )
    table_page = doc.new_page()
    table_page.insert_text((72, 72), "Table 1")
    picture = fitz.open()
    picture.new_page(width=50, height=50)
    png = picture[0].get_pixmap().tobytes("png")
    table_page.insert_image(fitz.Rect(40, 100, 560, 700), stream=png)
    data = doc.tobytes()
    doc.close()
    return data


def test_pdf_table_page_is_also_read_as_image():
    vision = FakeVision()
    data = make_mixed_pdf()
    assert files.pdf_visual_pages(data) == [1]
    result = asyncio.run(files.read_content(data, "rule.pdf", vision))
    assert result.startswith("[1쪽]")
    assert "[2쪽]" in result
    assert result.endswith(
        "[그림·표로 들어 있어 이미지로 읽은 쪽: 2쪽]\n영수증 8,800원"
    )
    assert len(vision.calls) == 1
    assert len(vision.calls[0][0]["content"]) == 2


def test_text_only_pdf_skips_vision():
    vision = FakeVision()
    data = make_pdf(["Receipt total 8800 won paid by card " * 20])
    result = asyncio.run(files.read_content(data, "a.pdf", vision))
    assert result.startswith("[1쪽]")
    assert vision.calls == []


def test_small_logo_page_skips_vision():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Cover")
    picture = fitz.open()
    picture.new_page(width=50, height=50)
    page.insert_image(
        fitz.Rect(72, 100, 110, 130), stream=picture[0].get_pixmap().tobytes("png")
    )
    assert files.pdf_visual_pages(doc.tobytes()) == []


def test_visual_pages_are_capped():
    data = make_pdf([""] * 9)
    assert files.pdf_visual_pages(data) == [0, 1, 2, 3]


def test_agent_gets_requester_knowledge_tool(monkeypatch):
    from app import kamakama

    seen = {}

    def fake_tools(client, user_id):
        seen["user"] = user_id
        return ["KNOWLEDGE"]

    class FakeAgent:
        async def ainvoke(self, payload, config):
            return {"messages": [SimpleNamespace(text="답")]}

    def fake_create_agent(model, agent_tools, system_prompt):
        seen["tools"] = agent_tools
        return FakeAgent()

    monkeypatch.setattr(kamakama, "get_knowledge_query_tools", fake_tools)
    monkeypatch.setattr(kamakama, "create_agent", fake_create_agent)
    monkeypatch.setattr(kamakama, "ChatOpenAI", lambda **kwargs: None)
    answer = asyncio.run(kamakama.run_agent(None, None, "C", "1.0", "질문", "U1"))
    assert answer == "답"
    assert seen["user"] == "U1"
    assert seen["tools"][-1] == "KNOWLEDGE"
    assert {t.name for t in seen["tools"][:-1]} == {
        "search_drive_files",
        "read_drive_file",
        "get_sheet_tabs",
        "read_sheet",
    }
