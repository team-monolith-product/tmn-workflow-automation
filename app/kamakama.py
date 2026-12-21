import asyncio
import os
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from langchain.agents import create_agent
from langchain_openai import ChatOpenAI
from slack_sdk.web.async_client import AsyncWebClient

from api import google_drive_files as drive
from api.google_sheets_writer import (
    get_data_validation,
    get_values,
    get_values_batch,
    post_values_batch_update,
)
from api.slack import download_file
from app.knowledge import get_knowledge_query_tools
from app.tools.kamakama_tools import KAMAKAMA_TOOLS
from service.kamakama import admin_user_id, budget_sheets, business_channels
from service.kamakama_bot import store
from service.kamakama_bot.files import read_content
from service.kamakama_bot.proposal import (
    APPROVE_RE,
    NEEDS_APPROVAL,
    REJECT_RE,
    SHEET_NAME,
    ProposalError,
    cell_value,
    dropdown_options,
    is_short_reply,
    plan_apply,
    proposal_lines,
    take_proposal,
    take_upload,
    validate,
    wants_upload,
)
from service.llm import DEFAULT_MODEL, RESPONSES_OUTPUT_VERSION
from service.slack import is_slack_hosted_file, read_thread

from .event_dedup import is_duplicate_event
from .tool_status_handler import ToolStatusHandler

KST = timezone(timedelta(hours=9))
CHANNEL_FILE_DAYS = 30
SLACK_CHUNK = 3500
RECURSION_LIMIT = 120
BROADCAST_RE = re.compile(r"채널(에|로)(도)? *(전송|공유|올려|보내)")
MIME_BY_SUFFIX = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "heic": "image/heic",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "hwp": "application/x-hwp",
    "hwpx": "application/hwp+zip",
}

SYSTEM_PROMPT = f"""너는 팀모노리스 정산팀의 슬랙 봇 '카마카마봇'이다. 실무자가 사업 채널 스레드에서 너를 불러 요청한 일을 확인해 답한다.

[자료]
- 정산 규칙·매뉴얼·규정은 사업운영 공유드라이브에 있다. 사업 폴더마다 '# 정산 매뉴얼 등' 폴더가 있고, 재단·교육청 지침과 사내 규정 PDF가 들어 있다.
  search_drive_files 로 찾고 read_drive_file 로 열어 근거(파일명과 쪽수·조항)를 붙여 답한다. 자료에 없는 내용은 "자료에 없음"이라고 하고 추측하지 않는다.
- 사업별 시트 ID 는 요청 정보의 '사업 시트'에 있다. 지출내역 탭 이름은 '{SHEET_NAME}'이다. get_sheet_tabs·read_sheet 로 읽는다.
- 증빙은 드라이브 증빙 폴더에 있다. 하위 폴더 안 파일까지 반드시 열어 금액·날짜를 확인한다. 열어 보지 않고 있다고 하지 않는다.
- 세금계산서는 영수증을 대신하는 금액 증빙으로 인정한다(둘 중 하나면 됨).
- 예전 결정·관행·채널에 쌓인 요청 글·노션 문서가 필요하면 query_knowledge 로 사내 지식베이스를 찾는다. 근거로 쓴 대화는 채널·날짜를 붙인다.
- 너는 읽기만 할 수 있다. 쓰기는 아래 블록으로 제안만 한다.

[시트 기록이 필요할 때 — 제안만]
지출내역 C열(세목)·J열(비고)·K열(업로드 증빙서류)·L열(누락 증빙서류)·M열(증빙 완료 체크, TRUE/FALSE)만 바꿀 수 있다.
C열의 to 는 그 시트 C열 드롭다운에 있는 이름을 글자 그대로 적는다. from 에는 방금 시트에서 읽은 현재값을 정확히(빈칸은 "") 적는다.
바꾸는 게 맞다고 확인되면 답변 맨 끝에 아래 블록을 붙이고, 본문에는 "정산 담당자 승인 후 반영돼요"라고 적는다. 이미 원하는 값이면 제안하지 않는다.
```proposal
{{"spreadsheet_id": "<시트ID>", "changes": [{{"cell": "M16", "from": "FALSE", "to": "TRUE", "why": "세금계산서 확인"}}]}}
```

[슬랙 파일을 드라이브로]
요청 정보에 '[드라이브 업로드 후보]' 목록이 붙으면, 요청에 맞는 파일만 골라 답변 맨 끝에 아래 블록을 붙인다. 목록에 없는 ID는 무시된다.
```drive_upload
{{"file_ids": ["F0ABC123"]}}
```
- 범위를 말하지 않았으면 이 스레드 첨부만 고른다. '이미 올림' 표시된 파일은 고르지 않는다.
- 기업연계 AI API 사용료 관련 서류는 고르지 않고, 뺀 이유를 한 줄 적는다.
- 넣을 곳은 그 사업의 #미분류 폴더로 정해져 있다. 본문엔 고른 파일과 이유만 짧게 적는다.

[그 밖의 변경 요청]
금액·공급가·부가세 수정, 행 추가/삭제, 이체·지결서·지급계산서, 드라이브 안 파일 이동/개명은
답변 첫 줄을 `{NEEDS_APPROVAL}`로 시작하고 무엇을 어떻게 바꿔야 하는지(행·금액·이유)만 적는다.

[답변 쓰는 법]
- 슬랙 스레드에 그대로 올라간다. 한국어, 표 금지, 슬랙 형식(*굵게*, • 목록).
- 첫 줄에 결론(숫자·예/아니오)부터. 본문은 5줄 이내가 기본.
- 목록은 3~5개까지만. 더 많으면 대표 몇 개 + "외 N건".
- 항목마다 행번호·업체·금액만. 방법 설명이나 앞 내용 되풀이는 쓰지 않는다.
- 사람이 해야 할 일이 있으면 마지막 줄에 "할 일: ~".
- 확인 못 한 것은 못 했다고 적는다. 추측으로 '해소'라고 하지 않는다.
- 주민번호·계좌번호·신분증 내용 등 개인정보는 쓰지 않는다. 인건비·급여 개인별 금액은 묻더라도 답하지 않는다.
"""

_thread_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_write_lock = asyncio.Lock()
_names: dict[str, str] = {}


def channel_business() -> dict[str, str]:
    return {channel: name for name, channel in business_channels().items()}


def dropzones() -> dict[str, str]:
    raw = os.environ["KAMAKAMA_DROPZONES"]
    return {
        name.strip(): folder.strip()
        for name, folder in (p.split("=", 1) for p in raw.split(",") if p.strip())
    }


def sheet_note(business: str) -> str:
    for sheet in budget_sheets():
        if sheet["name"] == business:
            return f"{sheet['id']} (탭 '{SHEET_NAME}')"
    return (
        "등록된 시트 없음 — 드라이브에서 '[내부용]'으로 시작하는 사업 시트를 찾아 볼 것"
    )


def clean(text: str, bot_user_id: str) -> str:
    text = re.sub(rf"<@{bot_user_id}>\s*", "", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text)
    return text.strip()


def thread_of(event: dict) -> str:
    return event.get("thread_ts") or event["ts"]


def when(ts: float) -> str:
    return datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M")


async def name_of(client: AsyncWebClient, user: str | None) -> str:
    if not user:
        return "알 수 없음"
    if user not in _names:
        profile = (await client.users_info(user=user))["user"]
        _names[user] = (
            profile["profile"].get("display_name") or profile.get("real_name") or user
        )
    return _names[user]


async def post(
    client: AsyncWebClient, channel: str, thread: str, text: str, broadcast=False
) -> None:
    for start in range(0, len(text), SLACK_CHUNK):
        await client.chat_postMessage(
            channel=channel,
            thread_ts=thread,
            text=text[start : start + SLACK_CHUNK],
            reply_broadcast=broadcast and start == 0,
        )


async def react(client: AsyncWebClient, event: dict, emoji: str) -> None:
    await client.reactions_add(
        channel=event["channel"], timestamp=event["ts"], name=emoji
    )


async def collect_thread(client: AsyncWebClient, event: dict, bot_user_id: str):
    thread = await read_thread(client, event["channel"], thread_of(event), event["ts"])
    lines, files = [], []
    for message in thread.messages:
        is_bot = message.get("bot_id") or message.get("user") == bot_user_id
        who = "카마카마봇" if is_bot else await name_of(client, message.get("user"))
        lines.append(
            f"--- {who} ({when(float(message['ts']))})\n"
            f"{clean(message.get('text', ''), bot_user_id)}"
        )
        for file in message.get("files", []):
            if not is_slack_hosted_file(file):
                continue
            lines.append(f"(첨부: {file['name']})")
            files.append(
                {
                    "id": file["id"],
                    "name": file["name"],
                    "user": who,
                    "ts": float(message["ts"]),
                    "where": "스레드",
                    "file": file,
                }
            )
    return "\n".join(lines), files


async def read_attachments(files: list[dict]) -> str:
    token = os.environ["KAMAKAMA_BOT_TOKEN"]
    parts = []
    for item in files:
        content = await download_file(item["file"]["url_private_download"], token)
        text = await read_content(content, item["name"])
        parts.append(f"[첨부 {item['name']}]\n{text}")
    return "\n\n".join(parts)


async def upload_candidates(
    client: AsyncWebClient, channel: str, thread_files: list[dict]
) -> dict[str, dict]:
    candidates = {f["id"]: f for f in thread_files}
    since = time.time() - CHANNEL_FILE_DAYS * 86400
    page = 1
    while True:
        response = await client.files_list(
            channel=channel, ts_from=f"{since:.0f}", count=200, page=page
        )
        for file in response["files"]:
            if file["id"] in candidates or not is_slack_hosted_file(file):
                continue
            candidates[file["id"]] = {
                "id": file["id"],
                "name": file["name"],
                "user": await name_of(client, file.get("user")),
                "ts": float(file.get("created", 0)),
                "where": "채널",
                "file": file,
            }
        if page >= response.get("paging", {}).get("pages", 1):
            return candidates
        page += 1


async def candidates_text(candidates: dict[str, dict]) -> str:
    if not candidates:
        return "\n[드라이브 업로드 후보]\n(스레드·채널에 올릴 파일이 없음)\n"
    uploaded = await asyncio.to_thread(store.uploaded_ids, list(candidates))
    ordered = sorted(
        candidates.values(), key=lambda c: (c["where"] != "스레드", -c["ts"])
    )
    lines = [
        f"- {c['id']} | {c['name']} | {c['user']} | {when(c['ts'])} | {c['where']}"
        + (" | 이미 올림" if c["id"] in uploaded else "")
        for c in ordered
    ]
    return (
        f"\n[드라이브 업로드 후보 — 스레드 첨부 + 최근 {CHANNEL_FILE_DAYS}일 채널 파일]\n"
        "ID | 파일명 | 올린 사람 | 올린 때 | 위치\n" + "\n".join(lines) + "\n"
    )


async def run_agent(
    client: AsyncWebClient,
    say,
    channel: str,
    thread: str,
    prompt: str,
    user_id: str | None,
) -> str:
    model = ChatOpenAI(model=DEFAULT_MODEL, output_version=RESPONSES_OUTPUT_VERSION)
    tools = KAMAKAMA_TOOLS + get_knowledge_query_tools(client, user_id)
    agent = create_agent(model, tools, system_prompt=SYSTEM_PROMPT)
    status = ToolStatusHandler(
        say=say, thread_ts=thread, slack_client=client, channel=channel
    )
    response = await agent.ainvoke(
        {"messages": [{"role": "user", "content": prompt}]},
        {"callbacks": [status], "recursion_limit": RECURSION_LIMIT},
    )
    return response["messages"][-1].text.strip() or "(답변이 비어 있어요)"


async def attach_proposal(answer: str, channel: str, thread: str) -> str:
    answer, raw = take_proposal(answer)
    if raw is None:
        return answer
    try:
        spreadsheet_id, changes = validate(raw)
    except ProposalError as error:
        return answer + f"\n\n(시트 기록 제안이 잘못돼 버렸어요: {error})"
    before = await asyncio.to_thread(store.list_proposals, channel, thread)
    await asyncio.to_thread(
        store.save_proposals, channel, thread, spreadsheet_id, changes
    )
    after = await asyncio.to_thread(store.list_proposals, channel, thread)
    new_cells = {(spreadsheet_id, c["cell"]) for c in changes}
    kept = sum(1 for p in before if (p["spreadsheet_id"], p["cell"]) not in new_cells)
    tail = (
        f"\n앞서 승인 대기 중인 {kept}칸과 합쳐 모두 {len(after)}칸이 대기 중이에요."
        if kept
        else ""
    )
    return (
        answer
        + "\n\n*시트 기록 제안*\n"
        + "\n".join(proposal_lines(changes))
        + tail
        + f"\n<@{admin_user_id()}> 이 스레드에 `@kamakamabot 승인` 이라고 쓰면 대기 중인 칸을 모두 반영하고,"
        " `@kamakamabot 반려`면 모두 취소해요."
    )


def mime_of(name: str) -> str:
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return MIME_BY_SUFFIX.get(suffix, "application/octet-stream")


async def upload_one(item: dict, folder: str) -> str | None:
    if not await asyncio.to_thread(
        store.claim_upload, item["id"], folder, item["name"]
    ):
        return None
    try:
        content = await download_file(
            item["file"]["url_private_download"], os.environ["KAMAKAMA_BOT_TOKEN"]
        )
        created = await asyncio.to_thread(
            drive.post_file_upload, item["name"], folder, content, mime_of(item["name"])
        )
    except Exception:
        await asyncio.to_thread(store.release_upload, item["id"])
        raise
    await asyncio.to_thread(store.finish_upload, item["id"], created["id"])
    return created["id"]


async def attach_upload(answer: str, business: str, candidates: dict[str, dict]) -> str:
    answer, ids = take_upload(answer)
    if ids is None:
        return answer
    folder = dropzones().get(business)
    if not folder:
        return answer + (
            f"\n\n이 채널({business})은 드라이브 #미분류 폴더가 정해져 있지 않아 올리지 못했어요."
            f" <@{admin_user_id()}> 확인 부탁드려요."
        )
    done, skipped, failed = [], [], []
    for file_id in ids:
        item = candidates.get(file_id)
        if item is None:
            skipped.append(f"{file_id} (후보 목록에 없음)")
            continue
        try:
            created = await upload_one(item, folder)
        except Exception as error:
            print(f"[카마카마] 업로드 실패 {file_id}: {error!r}")
            failed.append(f"{item['name']} ({type(error).__name__})")
            continue
        if created is None:
            skipped.append(f"{item['name']} (이미 올림)")
        else:
            done.append(item["name"])
    lines = []
    if done:
        lines.append(
            f"📁 *{business} #미분류*에 올렸어요 ({len(done)}개): "
            f"<https://drive.google.com/drive/folders/{folder}|폴더 열기>\n• "
            + "\n• ".join(done)
        )
    if skipped:
        lines.append("건너뛴 파일:\n• " + "\n• ".join(skipped))
    if failed:
        lines.append(
            f"올리지 못한 파일 — <@{admin_user_id()}> 확인 부탁드려요:\n• "
            + "\n• ".join(failed)
        )
    return answer + "\n\n" + ("\n".join(lines) or "올릴 파일이 없었어요.")


def mark_needs_approval(answer: str) -> str:
    stripped = answer.lstrip()
    if not stripped.startswith(NEEDS_APPROVAL):
        return answer
    return (
        f"<@{admin_user_id()}> 승인이 필요한 요청이에요. 봇은 아무것도 바꾸지 않았어요.\n"
        + stripped[len(NEEDS_APPROVAL) :].lstrip()
    )


async def handle_request(client, say, event: dict, bot_user_id: str, business: str):
    channel, thread = event["channel"], thread_of(event)
    request = clean(event.get("text", ""), bot_user_id)
    transcript, thread_files = await collect_thread(client, event, bot_user_id)
    requester = await name_of(client, event.get("user"))
    prompt = (
        f"[슬랙 요청]\n채널 사업: {business}\n사업 시트: {sheet_note(business)}\n"
        f"채널 ID: {channel}\n요청자: {requester}\n"
        f"요청 메시지: {request}\n\n[스레드 전체 — 맨 위가 원글]\n{transcript}\n"
    )
    if thread_files:
        prompt += "\n[스레드 첨부 내용]\n" + await read_attachments(thread_files) + "\n"
    candidates: dict[str, dict] = {}
    if wants_upload(request, transcript):
        candidates = await upload_candidates(client, channel, thread_files)
        prompt += await candidates_text(candidates)
    answer = await run_agent(client, say, channel, thread, prompt, event.get("user"))
    answer = await attach_proposal(answer, channel, thread)
    answer = await attach_upload(answer, business, candidates)
    answer = mark_needs_approval(answer)
    await post(client, channel, thread, answer, bool(BROADCAST_RE.search(request)))


async def current_values(proposals: list[dict]) -> dict[tuple[str, str], str]:
    by_sheet: dict[str, list[str]] = defaultdict(list)
    for p in proposals:
        by_sheet[p["spreadsheet_id"]].append(p["cell"])
    values = {}
    for spreadsheet_id, cells in by_sheet.items():
        ranges = [f"'{SHEET_NAME}'!{cell}" for cell in cells]
        payload = await asyncio.to_thread(get_values_batch, spreadsheet_id, ranges)
        for cell, value_range in zip(cells, payload["valueRanges"], strict=True):
            rows = value_range.get("values") or [[""]]
            values[(spreadsheet_id, cell)] = str(rows[0][0]) if rows[0] else ""
    return values


async def dropdowns_for(proposals: list[dict]) -> dict[tuple[str, str], set[str]]:
    options = {}
    for p in proposals:
        if p["cell"][0] != "C":
            continue
        metadata = await asyncio.to_thread(
            get_data_validation, p["spreadsheet_id"], f"'{SHEET_NAME}'!{p['cell']}"
        )
        kind, values = dropdown_options(metadata)
        if kind == "ONE_OF_RANGE" and values:
            source = values[0].lstrip("=").replace("$", "")
            payload = await asyncio.to_thread(get_values, p["spreadsheet_id"], source)
            values = [v for row in payload.get("values", []) for v in row]
        options[(p["spreadsheet_id"], p["cell"])] = {
            str(v).strip() for v in values if str(v).strip()
        }
    return options


async def apply_proposals(client, event: dict, proposals: list[dict]) -> None:
    channel, thread = event["channel"], thread_of(event)
    async with _write_lock:
        current = await current_values(proposals)
        dropdowns = await dropdowns_for(proposals)
        plan = plan_apply(proposals, current, dropdowns)
        by_sheet: dict[str, list[dict]] = defaultdict(list)
        for p in plan["write"]:
            by_sheet[p["spreadsheet_id"]].append(
                {"range": f"'{SHEET_NAME}'!{p['cell']}", "values": [[cell_value(p)]]}
            )
        for spreadsheet_id, data in by_sheet.items():
            await asyncio.to_thread(post_values_batch_update, spreadsheet_id, data)
        await asyncio.to_thread(
            store.delete_proposals,
            channel,
            thread,
            [(p["spreadsheet_id"], p["cell"]) for p in proposals],
        )
    lines = []
    if plan["write"]:
        lines.append(
            f"시트에 반영했어요 ({len(plan['write'])}칸): "
            + ", ".join(p["cell"] for p in plan["write"])
        )
    if plan["already"]:
        lines.append(
            f"이미 반영돼 있던 칸 ({len(plan['already'])}칸): "
            + ", ".join(p["cell"] for p in plan["already"])
        )
    if plan["stale"]:
        lines.append("건드리지 않은 칸:\n• " + "\n• ".join(plan["stale"]))
    await post(client, channel, thread, "\n".join(lines) or "바꿀 칸이 없었어요.")


async def dispatch(client, say, event: dict, bot_user_id: str) -> None:
    business = channel_business().get(event["channel"])
    if business is None:
        print(f"[카마카마] 등록 안 된 채널 멘션 무시: {event['channel']}")
        return
    channel, thread = event["channel"], thread_of(event)
    text = clean(event.get("text", ""), bot_user_id)
    async with _thread_locks[f"{channel}:{thread}"]:
        await react(client, event, "eyes")
        pending = await asyncio.to_thread(store.list_proposals, channel, thread)
        approve = is_short_reply(text, APPROVE_RE)
        reject = is_short_reply(text, REJECT_RE)
        if pending and (approve or reject):
            if event.get("user") != admin_user_id():
                await post(
                    client,
                    channel,
                    thread,
                    f"시트 기록 승인은 <@{admin_user_id()}>만 할 수 있어요.",
                )
                return
            if reject:
                await asyncio.to_thread(store.clear_proposals, channel, thread)
                await post(
                    client,
                    channel,
                    thread,
                    "제안을 취소했어요. 시트는 바꾸지 않았어요.",
                )
                return
            await apply_proposals(client, event, pending)
            return
        try:
            await handle_request(client, say, event, bot_user_id, business)
        except Exception as error:
            await post(
                client,
                channel,
                thread,
                f"처리 중 오류가 났어요. <@{admin_user_id()}> 확인 부탁드려요.\n"
                f"`{type(error).__name__}: {str(error)[:200]}`",
            )
            raise
        await react(client, event, "white_check_mark")


def register_kamakama_handlers(app_kamakama) -> None:

    @app_kamakama.event("app_mention")
    async def app_mention_kamakama(body, context, client, say):
        if is_duplicate_event(body):
            return
        event = body["event"]
        if event.get("bot_id"):
            return
        await dispatch(client, say, event, context["bot_user_id"])
