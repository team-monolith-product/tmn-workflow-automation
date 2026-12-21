import asyncio
import os
from typing import Annotated

from langchain_core.tools import tool
from pydantic import Field

from api import google_drive_files as drive
from service.kamakama_bot.files import GOOGLE_EXPORTS, read_content
from service.knowledge.query import (
    DEFAULT_CHAR_LIMIT,
    QUERY_TOOL_DESCRIPTION,
    run_query,
)

KNOWLEDGE_ACTOR = "bot:kamakama"
MAX_FILE_BYTES = 20 * 1024 * 1024
FOLDER_MIME = "application/vnd.google-apps.folder"
SHEET_CHAR_LIMIT = 30000


def business_drive_id() -> str:
    return os.environ["KAMAKAMA_BUSINESS_DRIVE_ID"]


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def build_query(
    name_contains: str | None, full_text: str | None, folder_id: str | None
) -> str:
    terms = ["trashed = false"]
    if name_contains:
        terms.append(f"name contains '{_quote(name_contains)}'")
    if full_text:
        terms.append(f"fullText contains '{_quote(full_text)}'")
    if folder_id:
        terms.append(f"'{_quote(folder_id)}' in parents")
    return " and ".join(terms)


def format_files(files: list[dict]) -> str:
    if not files:
        return "(찾은 파일이 없어요)"
    lines = []
    for f in files:
        kind = "폴더" if f["mimeType"] == FOLDER_MIME else f["mimeType"].split("/")[-1]
        lines.append(f"{f['id']} | {f['name']} | {kind} | {f['modifiedTime'][:10]}")
    return "ID | 이름 | 종류 | 수정일\n" + "\n".join(lines)


def format_values(value_ranges: list[dict]) -> str:
    parts = []
    for value_range in value_ranges:
        parts.append(f"[{value_range['range']}]")
        start = _first_row(value_range["range"])
        for offset, row in enumerate(value_range.get("values", [])):
            if any(str(c).strip() for c in row):
                parts.append(f"{start + offset}행: " + " | ".join(map(str, row)))
    text = "\n".join(parts)
    if len(text) > SHEET_CHAR_LIMIT:
        return text[:SHEET_CHAR_LIMIT] + "\n…(범위를 좁혀 다시 읽어 주세요)"
    return text


def _first_row(a1: str) -> int:
    cells = a1.rsplit("!", 1)[-1].split(":", maxsplit=1)[0]
    digits = "".join(c for c in cells if c.isdigit())
    return int(digits) if digits else 1


@tool(
    description="사업운영 공유드라이브에서 파일과 폴더를 찾는다. 결과는 ID·이름·종류·수정일."
)
async def search_drive_files(
    name_contains: Annotated[
        str | None, Field(description="파일 이름에 들어간 말")
    ] = None,
    full_text: Annotated[str | None, Field(description="파일 본문에 들어간 말")] = None,
    folder_id: Annotated[
        str | None, Field(description="이 폴더 바로 아래 항목만")
    ] = None,
    limit: Annotated[int, Field(description="최대 개수(100 이하)")] = 30,
) -> str:
    query = build_query(name_contains, full_text, folder_id)
    payload = await asyncio.to_thread(
        drive.get_files, query, business_drive_id(), min(limit, 100)
    )
    return format_files(payload.get("files", []))


@tool(
    description="드라이브 파일 하나를 열어 내용을 읽는다. PDF·한글·엑셀·이미지·구글 문서를 읽는다."
)
async def read_drive_file(
    file_id: Annotated[str, Field(description="드라이브 파일 ID")],
) -> str:
    meta = await asyncio.to_thread(drive.get_file, file_id)
    mime = meta["mimeType"]
    if mime == FOLDER_MIME:
        return "폴더예요. search_drive_files 에 folder_id 로 넣어 안의 파일을 보세요."
    if mime in GOOGLE_EXPORTS:
        export_mime, suffix = GOOGLE_EXPORTS[mime]
        content = await asyncio.to_thread(drive.get_file_export, file_id, export_mime)
        name = f"{meta['name']}.{suffix}"
    else:
        if int(meta.get("size", 0)) > MAX_FILE_BYTES:
            return f"{meta['name']} 는 20MB 가 넘어 열지 않았어요."
        content = await asyncio.to_thread(drive.get_file_media, file_id)
        name = meta["name"]
    text = await read_content(content, name)
    return f"[{meta['name']}] {meta.get('webViewLink', '')}\n{text}"


@tool(description="구글 시트의 제목과 탭 목록(행·열 수)을 본다.")
async def get_sheet_tabs(
    spreadsheet_id: Annotated[str, Field(description="시트 ID")],
) -> str:
    payload = await asyncio.to_thread(drive.get_spreadsheet, spreadsheet_id)
    lines = [payload["properties"]["title"]]
    for sheet in payload["sheets"]:
        props = sheet["properties"]
        grid = props.get("gridProperties", {})
        lines.append(
            f"- {props['title']} ({grid.get('rowCount')}행 {grid.get('columnCount')}열)"
        )
    return "\n".join(lines)


@tool(description="구글 시트의 값을 행 번호와 함께 읽는다.")
async def read_sheet(
    spreadsheet_id: Annotated[str, Field(description="시트 ID")],
    ranges: Annotated[
        list[str], Field(description="읽을 범위 목록. 예: '지출내역'!A1:O200")
    ],
) -> str:
    payload = await asyncio.to_thread(drive.get_values_batch, spreadsheet_id, ranges)
    return format_values(payload.get("valueRanges", []))


@tool(description=QUERY_TOOL_DESCRIPTION)
async def query_knowledge(sql: str, char_limit: int = DEFAULT_CHAR_LIMIT) -> str:
    return await asyncio.to_thread(
        run_query, sql, KNOWLEDGE_ACTOR, "query_knowledge", char_limit
    )


KAMAKAMA_TOOLS = [
    search_drive_files,
    read_drive_file,
    get_sheet_tabs,
    read_sheet,
    query_knowledge,
]
