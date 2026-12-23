"""
슬랙에 올라온 파일을 찾고 읽는 도구입니다.

찾기는 수집 중인 공개 채널만 봅니다. 비공개 채널과 DM 의 파일은 그 스레드
안에서만 읽을 수 있습니다.
"""

import asyncio
import base64
import subprocess
import unicodedata
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import requests
from langchain_core.tools import StructuredTool, tool
from slack_sdk.web.async_client import AsyncWebClient

from service.knowledge.attachments import Attachment, download, parse, slack_files
from service.knowledge.extract_file import IMAGES, MARKUP, SUPPORTED
from service.knowledge.files import KST, find_files, get_stored_file
from service.slack import SlackThread, escape, slack_users_list

WORKSPACE_URL = "https://monolith-keb2010.slack.com"
SHOWN = 8
READ_CHARS = 12_000
SOURCE_CODE = MARKUP | {".sql", ".js", ".ts", ".py", ".yaml", ".yml", ".xml", ".css"}

Kind = Literal["pdf", "excel", "word", "hwp", "ppt", "image", "video", "zip", "html"]

SLACK_FILE_GUIDE = (
    "\n"
    "**슬랙 파일**:\n"
    "- 대화의 [첨부 파일: ...] 은 이름일 뿐입니다. 내용이 필요하면 read_slack_file 로 읽고, 읽지 않은 내용을 추측하지 마세요.\n"
    "- 파일을 찾아 달라거나 달라고 하면 find_slack_file 로 찾아 스레드 링크로 답하세요. 이미 슬랙에 있는 파일을 다시 첨부하거나 새로 만들지 마세요.\n"
    "- 답은 파일마다 `📄 *<링크|파일 이름>*`, `올린 사람 · 날짜 · #채널`, 고른 이유 한 줄로 씁니다. 확실하면 1개, 헷갈리면 3개까지만 보여주세요. 이름이 비슷한 여러 판이면 최신을 앞에 두세요.\n"
    "- 못 찾으면 비슷한 말로 바꿔 한두 번 더 찾고, 그래도 없으면 찾아본 검색어와 공개 채널만 찾는다는 점을 알려주세요.\n"
    "- 제안서·보고서 같은 문서 파일은 만들지 말고 내용을 글로 써 주세요.\n"
)


def _message_url(thread: str, ts: str) -> str:
    channel, thread_ts = thread.split(":")
    url = f"{WORKSPACE_URL}/archives/{channel}/p{ts.replace('.', '')}"
    if ts == thread_ts:
        return url
    return f"{url}?thread_ts={thread_ts}&cid={channel}"


def _one_line(text: str) -> str:
    return escape(" ".join(text.split()))


def get_find_slack_file_tool(client: AsyncWebClient, channel: str) -> StructuredTool:
    """공개 채널의 파일을 찾는 도구를 만듭니다.

    Args:
        client: 슬랙 클라이언트
        channel: 질문한 채널 ID

    Returns:
        StructuredTool: 파일 찾기 도구
    """

    @tool
    async def find_slack_file(
        keywords: list[list[str]],
        kind: Kind | None = None,
        uploader: str | None = None,
        channel_name: str | None = None,
        since: date | None = None,
        until: date | None = None,
    ) -> str:
        """
        슬랙 공개 채널에 올라온 파일을 찾아 스레드 링크와 함께 돌려줍니다.
        파일 이름, 파일 속 글자(스캔본·캡처 포함), 올릴 때 나눈 대화를 함께 봅니다.

        Args:
            keywords: 개념마다 한 묶음. 글자가 그대로 들어 있어야 걸리므로 묶음 안에
                비슷한 말을 함께 넣습니다. "숙소 견적서" 는
                [["숙소", "호텔", "객실"], ["견적"]]. 짧은 핵심어로 쓰고 조사는 뺍니다.
                사람·날짜·종류·채널은 여기 말고 아래 조건에 넣습니다.
                조건만으로 찾으면 빈 목록
            kind: 파일 종류. 사진이나 캡처를 찾을 때는 image
            uploader: 올린 사람 이름
            channel_name: 채널 이름 일부. 사용자가 채널을 말했을 때만
            since: 이 날부터 올라온 파일 (YYYY-MM-DD)
            until: 이 날까지 올라온 파일 (YYYY-MM-DD)

        Returns:
            관련도 순 파일 목록. 파일 ID 는 read_slack_file 에 넣습니다
        """
        if not (any(keywords) or kind or uploader or channel_name or since or until):
            return "검색어나 조건을 하나 이상 넣으세요."
        members = (await slack_users_list(client))["members"]
        names = {m["id"]: m.get("real_name") or m.get("name", "") for m in members}
        users = None
        if uploader:
            wanted = uploader.replace(" ", "").lower()
            users = [
                (m["id"], m["profile"]["email"])
                for m in members
                if (m.get("profile") or {}).get("email")
                and any(
                    wanted in name.replace(" ", "").lower()
                    for name in (names[m["id"]], m["profile"].get("display_name", ""))
                )
            ]
            if not users:
                return f"{uploader} 이름의 구성원이 없습니다."

        rows = await asyncio.to_thread(
            find_files,
            keywords,
            here=channel,
            kind=kind,
            channel=channel_name,
            users=users,
            since=since,
            until=until,
        )
        unique = {(row["thread"], row["title"]): row for row in reversed(rows)}
        shown = [row for row in rows if unique[row["thread"], row["title"]] is row]
        if not shown:
            return "찾은 파일이 없습니다. 공개 채널에 올라온 파일만 찾습니다."
        groups = sum(any(word.strip() for word in words) for words in keywords)
        lines = []
        for row in shown[:SHOWN]:
            uploaded = row["uploaded_at"].astimezone(KST).strftime("%Y-%m-%d %H:%M")
            lines.append(
                f"- {_one_line(row['title'])} (파일 ID {row['file_id']})\n"
                f"  {names.get(row['user_id'], '봇')} · {uploaded} · #{row['channel']}"
                f" · 검색어 묶음 {groups}개 중 {row['matched']}개 일치\n"
                f"  링크: {_message_url(row['thread'], row['ts'])}\n"
                f"  스레드: {_one_line(row['thread_title'] or '')[:100]}"
            )
            if row["snippet"]:
                lines.append(f"  내용: {_one_line(row['snippet'])}")
        return "\n".join(lines)

    return find_slack_file


def _render(data: bytes, suffix: str, start: int) -> tuple[list[str], bool]:
    with TemporaryDirectory() as folder:
        batch = parse(data, suffix, folder=Path(folder), start=start)
        images = [
            base64.b64encode(path.read_bytes()).decode("ascii")
            for path in sorted(Path(folder).glob("*.png"))
        ]
    return images, batch.more


def _read_live(file: Attachment, offset: int) -> str | tuple[list[str], bool]:
    suffix = Path(file.name).suffix.lower()
    try:
        data = download(file)
    except OverflowError:
        return "(100MB 를 넘어 읽지 않는 파일입니다)"
    if suffix in SOURCE_CODE:
        return parse(data, ".txt").text
    if suffix not in IMAGES:
        native = parse(data, suffix)
        if native.password_required:
            return "(암호가 걸린 파일입니다)"
        if native.text.strip():
            return native.text
        if suffix in {".hwp", ".csv", ".txt"}:
            return ""
    return _render(data, suffix, offset)


def get_read_slack_file_tool(thread: SlackThread) -> StructuredTool:
    """슬랙 파일의 내용을 읽는 도구를 만듭니다.

    Args:
        thread: 지금 대화 중인 스레드

    Returns:
        StructuredTool: 파일 읽기 도구
    """

    @tool
    async def read_slack_file(file: str, offset: int = 0) -> str | list[dict[str, Any]]:
        """
        슬랙에 올라온 파일의 내용을 읽습니다. 이미지와 스캔본은 그림으로 직접 봅니다.
        PDF·한글·워드·엑셀·PPT·이미지·텍스트·HTML·ZIP 을 읽습니다.

        Args:
            file: 지금 스레드의 [첨부 파일: ...] 에 보인 이름 그대로, 또는
                find_slack_file 이 준 파일 ID
            offset: 이어 읽을 위치. 처음에는 0, 다음부터는 결과가 알려준 값

        Returns:
            파일 내용과 이어 읽을 위치
        """
        name = unicodedata.normalize("NFC", file)
        attached = slack_files(thread.messages)
        found = next(
            (
                f
                for f in reversed(attached)
                if name in (unicodedata.normalize("NFC", f.name), f.key.split(":")[0])
            ),
            None,
        )
        file_id = found.key.split(":")[0] if found else name
        stored = await asyncio.to_thread(get_stored_file, file_id)
        if found is None and stored is None:
            names = ", ".join(unicodedata.normalize("NFC", f.name) for f in attached)
            return f"{file} 을(를) 찾지 못했습니다. 이 스레드의 파일: {names or '없음'}"

        text = ""
        if stored:
            found, text = (found or stored[0]), stored[1]
        title = unicodedata.normalize("NFC", found.name)
        suffix = Path(title).suffix.lower()
        if suffix not in SUPPORTED | SOURCE_CODE:
            return f"{title} 은(는) 내용을 읽을 수 없는 형식입니다."
        if suffix in IMAGES or not text:
            try:
                content = await asyncio.to_thread(_read_live, found, offset)
            except (requests.RequestException, subprocess.SubprocessError) as error:
                print(f"슬랙 파일 읽기 실패 {found.key}: {type(error).__name__}")
                return f"{title} 을(를) 열지 못했습니다. 지워졌거나 손상된 파일일 수 있습니다."
            if isinstance(content, tuple):
                images, more = content
                if not images:
                    return f"{title} 에서 읽을 내용을 찾지 못했습니다."
                end = offset + len(images)
                note = f"[{title}: {offset + 1}~{end}번째 그림"
                note += f". 이어 보려면 offset={end}]" if more else ", 끝]"
                return [{"type": "text", "text": note}] + [
                    {"type": "image", "base64": image, "mime_type": "image/png"}
                    for image in images
                ]
            text = content
        if not text.strip():
            return f"{title} 에는 글자가 없습니다."
        end = min(offset + READ_CHARS, len(text))
        note = f"[{title}: 전체 {len(text)}자 중 {offset}~{end}자"
        note += f". 이어 읽으려면 offset={end}]" if end < len(text) else ", 끝]"
        return f"{note}\n{text[offset:end]}"

    return read_slack_file
