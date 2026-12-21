"""
슬랙 메시지의 text 밖에 있는 내용(공유한 메시지·첨부 파일)을 다룹니다.

슬랙 메시지의 text 에는 사람이 친 글만 있습니다. 다른 메시지를 공유하면 원문이
attachments 에, 파일을 올리면 이름과 내려받기 주소만 files 에 들어갑니다.

공유한 메시지는 글자라 대화 기록에 바로 붙입니다. 파일은 이름만 보이고, 내용은
필요할 때 봇 토큰으로 내려받아 읽습니다. 글자로 바로 읽히는 파일(텍스트·스니펫·
PDF·HWP)만 읽고, 이미지 같은 나머지는 읽지 않습니다.
"""

import tempfile
import unicodedata
from typing import Any
from urllib.parse import urlparse

import aiohttp

from service.slack import is_slack_hosted_file

# 이보다 큰 파일은 내려받지 않는다.
MAX_FILE_BYTES = 20 * 1024 * 1024

_TEXT_MIMETYPES = {
    "application/json",
    "application/xml",
    "application/x-yaml",
    "application/sql",
}


def file_name(file: dict[str, Any]) -> str:
    """에이전트에게 보이는 파일 이름입니다.

    맥에서 올린 한글 이름은 NFD 로 온다. 에이전트가 쓰는 완성형(NFC)으로 바꾼다.

    Args:
        file: 메시지의 files 항목

    Returns:
        str: 완성형 파일 이름
    """
    return unicodedata.normalize("NFC", file["name"])


def file_kind(file: dict[str, Any]) -> str | None:
    """글자로 읽을 수 있는 파일의 종류입니다.

    Args:
        file: 메시지의 files 항목. is_slack_hosted_file 을 통과한 것

    Returns:
        str | None: "pdf"·"hwp"·"hwpx"·"text". 읽지 않는 파일이면 None
    """
    name = file["name"].lower()
    mimetype = file.get("mimetype", "")
    if mimetype == "application/pdf" or name.endswith(".pdf"):
        return "pdf"
    if name.endswith(".hwpx"):
        return "hwpx"
    if name.endswith(".hwp"):
        return "hwp"
    if mimetype.startswith("text/") or mimetype in _TEXT_MIMETYPES:
        return "text"
    return None


def _pdf_text(data: bytes) -> str:
    """PDF 의 글자를 꺼냅니다."""
    import fitz

    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except fitz.FileDataError:
        return "(열 수 없는 PDF 입니다)"
    if doc.needs_pass:
        return "(암호가 걸린 PDF 라 읽을 수 없습니다)"
    return "\n".join(page.get_text() for page in doc)


def _hwp_text(data: bytes, suffix: str) -> str:
    """HWP·HWPX 의 글자를 꺼냅니다. gethwp 는 파일 경로만 받습니다."""
    from gethwp import read_hwp, read_hwpx

    with tempfile.NamedTemporaryFile(suffix=suffix) as f:
        f.write(data)
        f.flush()
        return read_hwpx(f.name) if suffix == ".hwpx" else read_hwp(f.name)


def _decode(data: bytes) -> str:
    """텍스트 파일을 읽습니다. 윈도우에서 만든 CSV 는 CP949 로 옵니다."""
    for encoding in ("utf-8-sig", "cp949"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return "(글자를 읽을 수 없는 파일입니다)"


def extract_text(data: bytes, kind: str) -> str:
    """파일 바이트를 글자로 바꿉니다. CPU 를 쓰므로 asyncio.to_thread 로 부릅니다.

    Args:
        data: 파일 내용
        kind: file_kind 가 정한 종류

    Returns:
        str: 파일 글자
    """
    if kind == "pdf":
        text = _pdf_text(data)
    elif kind in ("hwp", "hwpx"):
        text = _hwp_text(data, f".{kind}")
    else:
        text = _decode(data)
    return text.strip()


async def download_file(token: str, file: dict[str, Any]) -> bytes:
    """슬랙 파일을 내려받습니다. 봇 토큰에 files:read 가 있어야 합니다.

    Args:
        token: 봇 토큰
        file: 메시지의 files 항목. is_slack_hosted_file 을 통과한 것

    Returns:
        bytes: 파일 내용
    """
    url = file["url_private_download"]
    # 봇 토큰을 싣고 가니 슬랙 파일 서버가 아니면 가지 않는다.
    if urlparse(url).hostname != "files.slack.com":
        raise ValueError(f"슬랙 파일이 아닙니다: {file['name']}")
    async with aiohttp.ClientSession() as session:
        async with session.get(
            url, headers={"Authorization": f"Bearer {token}"}
        ) as resp:
            resp.raise_for_status()
            return await resp.read()


def _shared_messages(message: dict[str, Any]) -> list[str]:
    """메시지에 공유하거나 링크로 펼친 다른 메시지를 꺼냅니다."""
    shared = []
    for attachment in message.get("attachments", []):
        if not (attachment.get("is_share") or attachment.get("is_msg_unfurl")):
            continue
        if not attachment.get("text"):
            continue
        author = attachment.get("author_name") or attachment.get("author_subname")
        shared.append(
            f"[공유한 메시지 · {author or '알 수 없음'}]\n{attachment['text']}"
        )
    return shared


def attachments_note(message: dict[str, Any]) -> str:
    """메시지 text 뒤에 붙일 공유 메시지 원문과 첨부 파일 이름입니다.

    파일은 "[첨부 파일: a.pdf, b.png]" 한 줄로 이름만 보입니다. 운영 메일 도구가
    이 이름으로 붙일 파일을 고르고, 파일 읽기 도구가 이 이름으로 내용을 엽니다.

    메일에 붙일 수 없는 파일(지운 파일·외부 파일)은 보여주면 에이전트가 골랐다가
    "없는 파일" 이 되므로 뺍니다.

    Args:
        message: conversations_replies 의 메시지

    Returns:
        str: 줄바꿈으로 시작하는 덧붙일 글. 없으면 빈 문자열
    """
    parts = _shared_messages(message)
    names = [
        file_name(file)
        for file in message.get("files", [])
        if is_slack_hosted_file(file)
    ]
    if names:
        parts.append(f"[첨부 파일: {', '.join(names)}]")
    if not parts:
        return ""
    return "\n" + "\n".join(parts)
