"""Notion 페이지의 불완전한 파일과 빈 표도 마크다운으로 변환합니다."""

import re
from typing import Any

from notion_client import Client
from notion_client.errors import APIErrorCode, APIResponseError
from notion_to_md import NotionToMarkdown
from notion_to_md.utils import md
from notion_to_md.utils.notion import get_block_children


def _file_without_type_to_markdown(block: dict[str, Any], page_id: str) -> str | None:
    """파일 URL을 받지 못한 블록은 제목과 원본 블록 링크를 남깁니다."""
    content = block["file"]
    if "type" in content:
        # 정상 파일은 기존 변환기의 다운로드 링크 처리를 그대로 쓴다.
        return None

    # 실제 응답에 caption과 name만 있는 파일이 있다. 이 블록 하나 때문에
    # 페이지 전체를 잃지 않도록, 없는 다운로드 URL 대신 원본으로 연결한다.
    caption = "".join(item["plain_text"] for item in content.get("caption", [])).strip()
    name = content.get("name", "")
    title = caption or name or "file"
    if caption and name and caption != name:
        title = f"{caption} ({name})"
    title = re.sub(r"([\\\[\]])", r"\\\1", title.replace("\n", " "))
    url = f"https://www.notion.so/{page_id.replace('-', '')}#{block['id'].replace('-', '')}"
    return f"[{title}]({url})"


def _table_to_markdown(converter: NotionToMarkdown, block: dict[str, Any]) -> str:
    """행이 없는 표는 비우고, 정상 표는 기존 셀·표 렌더링을 유지합니다."""
    rows = []
    if block.get("has_children"):
        for child in get_block_children(converter.notion_client, block["id"]):
            if child["type"] == "table_row":
                rows.append(
                    [
                        converter.block_to_markdown(
                            {"type": "paragraph", "paragraph": {"rich_text": cell}}
                        )
                        for cell in child["table_row"].get("cells", [])
                    ]
                )
    # notion-to-md는 빈 행 목록에도 첫 행을 헤더로 읽어 IndexError가 난다.
    return md.table(rows) if rows else ""


class _IndexMarkdown(NotionToMarkdown):
    def block_list_to_markdown(self, blocks=None, total_pages=None, md_blocks=None):
        result = [] if md_blocks is None else md_blocks
        for block in blocks or []:
            try:
                super().block_list_to_markdown([block], total_pages, result)
            except APIResponseError as error:
                if error.code != APIErrorCode.ObjectNotFound or not block.get(
                    "synced_block", {}
                ).get("synced_from"):
                    raise
                print(f"Notion 동기화 원본 조회 불가 block={block['id']}")
        return result


def page_to_markdown(
    client: Client, page_id: str, *, file_blocks: list[dict[str, Any]] | None = None
) -> str:
    """페이지 본문과 파일명을 보존하며 마크다운 문자열로 변환합니다.

    Args:
        client: Notion 클라이언트
        page_id: 변환할 페이지 ID

    Returns:
        str: 페이지 본문의 마크다운
    """
    converter = (_IndexMarkdown if file_blocks is not None else NotionToMarkdown)(
        notion_client=client
    )

    def render_file(block: dict[str, Any]) -> str | None:
        content = block[block["type"]]
        if file_blocks is not None and content.get("type") == "file":
            file_blocks.append(block)
            return _file_without_type_to_markdown(
                {
                    "id": block["id"],
                    "file": {
                        "name": content.get("name") or block["type"],
                        "caption": content.get("caption", []),
                    },
                },
                page_id,
            )
        if block["type"] == "file":
            return _file_without_type_to_markdown(block, page_id)
        return None

    converter.set_custom_transformer("file", render_file)
    if file_blocks is not None:
        converter.config["parse_child_pages"] = False
        for kind in ("pdf", "image", "audio", "video"):
            converter.set_custom_transformer(kind, render_file)
    converter.set_custom_transformer(
        "table", lambda block: _table_to_markdown(converter, block)
    )
    blocks = converter.page_to_markdown(page_id)
    return converter.to_markdown_string(blocks).get("parent", "")
