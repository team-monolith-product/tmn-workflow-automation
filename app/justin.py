"""
Justin Bot — 미팅 보고서 / 제안서 자동 피드백 봇

Slack에서 @Justin을 멘션하면서 Notion 페이지 링크 또는 PDF 첨부파일을 전달하면,
Justin 프롬프트 MD 파일을 기반으로 피드백을 자동 생성합니다.

- 미팅 보고서: Notion 링크 → 마크다운 변환 → 피드백
- 제안서: PDF 첨부파일 → Responses API에 PDF를 그대로 올려 분석 → 피드백
"""

import asyncio
import base64
import re
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from api.slack import download_file
from service.llm import DEFAULT_MODEL, RESPONSES_OUTPUT_VERSION
from service.slack import slack_users_list

from .common import KST, notion_page_to_markdown, send_slack_answer
from .event_dedup import is_duplicate_event

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "justin_prompts"


@cache
def _load_prompt_file(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")


def extract_notion_page_id(text: str) -> str | None:
    """Slack 메시지에서 Notion 페이지 ID(32자 hex)를 추출합니다."""
    # Slack이 URL을 <url|label> 형식으로 감쌀 수 있으므로 < > 안도 탐색
    # notion.so/xxx-<32hex> 또는 notion.so/<32hex> 또는 notion.site/...
    match = re.search(
        r"notion\.(?:so|site)/(?:[\w-]+/)*(?:[\w-]+-)?([a-f0-9]{32})", text
    )
    if match:
        return match.group(1)

    # 하이픈이 포함된 UUID 형식 (8-4-4-4-12)
    match = re.search(
        r"notion\.(?:so|site)/(?:[\w-]+/)*(?:[\w-]+-)?([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})",
        text,
    )
    if match:
        return match.group(1).replace("-", "")

    return None


def detect_document_type(content: str) -> Literal["meeting", "proposal"]:
    """노션 페이지 내용을 분석하여 미팅 보고서 / 제안서를 판별합니다."""
    meeting_keywords = [
        "미팅 보고",
        "미팅보고",
        "회의록",
        "미팅 일시",
        "미팅 일정",
        "미팅 참석자",
        "참석자",
        "Follow-up",
        "후속 협업 가능성",
        "즉시 전달",
    ]
    proposal_keywords = [
        "제안서",
        "제안 배경",
        "사업 개요",
        "RFP",
        "수행 계획",
        "추진 전략",
        "기대 효과",
        "사업 이해",
        "입찰",
    ]

    meeting_score = sum(1 for kw in meeting_keywords if kw in content)
    proposal_score = sum(1 for kw in proposal_keywords if kw in content)

    return "proposal" if proposal_score > meeting_score else "meeting"


def _build_system_prompt(doc_type: Literal["meeting", "proposal"]) -> str:
    """문서 유형에 따라 시스템 프롬프트를 구성합니다."""
    today_str = datetime.now(tz=KST).strftime("%Y-%m-%d(%A)")

    if doc_type == "meeting":
        feedback_guide = _load_prompt_file("meeting_feedback.md")
        role_desc = "미팅 보고서 피드백"
        extra_guides = ""
    else:
        feedback_guide = _load_prompt_file("proposal_feedback.md")
        proposal_review = _load_prompt_file("proposal_review_page_by_page.md")
        role_desc = "제안서 피드백"
        extra_guides = (
            f"\n\n---\n\n" f"# 제안서 페이지별 리뷰 가이드\n\n{proposal_review}\n"
        )

    return (
        f"당신은 팀모노리스의 AI 피드백 시스템 *Justin*입니다.\n"
        f"오늘 날짜: {today_str}\n\n"
        f"## 역할\n"
        f"직원이 제출한 {role_desc}을(를) 수행합니다.\n"
        f"아래 피드백 가이드를 철저히 준수하여 피드백을 작성하세요.\n\n"
        f"## 슬랙 텍스트 포맷팅\n"
        f"- 슬랙은 마크다운이 아닌 자체 mrkdwn 포맷을 사용합니다.\n"
        f"- Bold: `*텍스트*` (별표 1개, **텍스트** 형식은 작동하지 않음)\n"
        f"- Italic: `_텍스트_` (언더스코어)\n"
        f"- Strikethrough: `~텍스트~` (물결표)\n"
        f"- Code: `` `코드` `` (백틱)\n"
        f"- Code block: ``` ```코드 블록``` ``` (백틱 3개)\n\n"
        f"---\n\n"
        f"# 피드백 가이드\n\n{feedback_guide}"
        f"{extra_guides}\n"
    )


def _pdf_content(
    data: bytes, filename: str, user_real_name: str, text: str
) -> list[dict]:
    encoded = base64.standard_b64encode(data)
    return [
        {
            "type": "input_file",
            "filename": filename,
            "file_data": f"data:application/pdf;base64,{encoded.decode('ascii')}",
        },
        {
            "type": "input_text",
            "text": (
                f"{user_real_name}님이 제출한 제안서 `{filename}`입니다.\n"
                f"피드백 가이드에 따라 피드백을 작성해주세요.\n"
                f"페이지별 리뷰 가이드가 있다면 해당 가이드도 참고하세요.\n\n"
                f"## 요청자의 슬랙 멘션 메시지 원문\n\n{text}"
            ),
        },
    ]


def _first_pdf(event: dict) -> dict | None:
    for file in event.get("files", []):
        name = file.get("name") or ""
        if file.get("mimetype") == "application/pdf" or name.lower().endswith(".pdf"):
            return file
    return None


def register_justin_handlers(app):
    """
    Justin 봇의 이벤트 핸들러를 등록합니다.
    """

    @app.event("app_mention")
    async def justin_app_mention(body, say):
        """
        Slack에서 @Justin을 멘션하면 Notion 페이지 또는 PDF를 읽고 피드백을 생성합니다.

        - Notion 링크가 있으면 → 미팅 보고서 피드백
        - PDF 첨부파일이 있으면 → 제안서 피드백 (네이티브 PDF)
        """
        if is_duplicate_event(body):
            return

        event = body.get("event")
        if event is None:
            return

        # 봇이 보낸 메시지는 무시 (자기 자신을 태그하는 무한 루프 방지)
        if event.get("bot_id"):
            return

        thread_ts = event.get("thread_ts") or event["ts"]
        channel = event["channel"]
        user = event.get("user")
        text = event["text"]

        # 입력 소스 판별: PDF 첨부 vs Notion 링크
        pdf = _first_pdf(event)
        page_id = extract_notion_page_id(text)

        if not pdf and not page_id:
            await say(
                "피드백할 문서를 함께 보내주세요.\n"
                "• 미팅 보고서: `@Justin <Notion 페이지 링크>`\n"
                "• 제안서: `@Justin` + PDF 파일 첨부",
                thread_ts=thread_ts,
            )
            return

        # 작성자 정보 조회
        user_real_name = "Unknown"
        if user:
            user_info_list = await slack_users_list(app.client)
            user_real_name = next(
                (
                    u.get("real_name", "Unknown")
                    for u in user_info_list["members"]
                    if u["id"] == user
                ),
                "Unknown",
            )

        filename = (pdf.get("name") or "제안서.pdf") if pdf else None
        status = await say(
            (
                f":hourglass_flowing_sand: `{filename}` PDF를 분석 중입니다..."
                if pdf
                else ":hourglass_flowing_sand: Notion 페이지를 읽고 있습니다..."
            ),
            thread_ts=thread_ts,
        )

        async def update(message: str):
            await app.client.chat_update(channel=channel, ts=status["ts"], text=message)

        if pdf:
            url = pdf.get("url_private_download") or pdf.get("url_private")
            try:
                data = await download_file(url, app.client.token)
            except Exception:
                await update("PDF 파일을 다운로드하는 데 실패했습니다.")
                raise
            doc_type = "proposal"
            label = f"`{filename}` 제안서"
            content = await asyncio.to_thread(
                _pdf_content, data, filename, user_real_name, text
            )
        else:
            try:
                page = await asyncio.to_thread(notion_page_to_markdown, page_id)
            except Exception:
                await update(
                    "Notion 페이지를 읽는 데 실패했습니다. 페이지 ID를 확인해주세요."
                )
                raise
            if not page:
                await update(
                    "Notion 페이지의 내용이 비어 있습니다. 페이지를 확인해주세요."
                )
                return
            doc_type = detect_document_type(page)
            label = "미팅 보고서" if doc_type == "meeting" else "제안서"
            content = (
                f"아래는 {user_real_name}님이 제출한 {label}입니다.\n"
                f"피드백 가이드에 따라 피드백을 작성해주세요.\n\n"
                f"---\n\n## 요청자의 슬랙 멘션 메시지 원문\n\n{text}\n\n"
                f"---\n\n{page}"
            )

        await update(f":hourglass_flowing_sand: {label} 피드백을 작성 중입니다...")
        try:
            prompt = await asyncio.to_thread(_build_system_prompt, doc_type)
            model = ChatOpenAI(
                model=DEFAULT_MODEL,
                output_version=RESPONSES_OUTPUT_VERSION,
                max_tokens=16384 if pdf else None,
            )
            feedback = await model.ainvoke(
                [SystemMessage(content=prompt), HumanMessage(content=content)]
            )
            await send_slack_answer(say, thread_ts, feedback.text)
        except Exception:
            await update("피드백 작성 또는 전송 중 오류가 발생했습니다.")
            raise
        await app.client.chat_delete(channel=channel, ts=status["ts"])
