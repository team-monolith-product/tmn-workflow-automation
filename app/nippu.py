"""
니뿌봇: 세금계산서 발행 (하영님 PC 의 invoice_listener.py 를 옮김)

흐름
1. 누구나 계산서 요청 글에 @nippu 를 태그한다.
2. LLM 이 등록증·글을 읽어 발행 정보를 제안하고, 봇이 금액을 계산해 미리보기를 올린다.
3. 하영님(NIPPU_DM_USER)만 같은 스레드에 "@nippu 승인" / "@nippu 반려" 할 수 있다.
4. 승인되면 볼타 API 로 발행하고, 국세청 승인번호가 나오면 알림·PDF·매출장 기록을 한다.

안전
- 기본은 연습 모드(BOLTA_MODE=test). live 일 때만 국세청에 실제로 전송된다.
- 같은 스레드는 다시 발행하지 않는다. 승인 대기 → 발행 중 전환을 DB 가 한 번만 허락한다.
- 볼타 응답을 못 받으면 다시 보내지 않는다(발행됐을 수 있다). 하영님이 "@nippu 상태" 로
  요청 관리번호를 조회해 찾는다.
- 매출장은 실제 발행일 때만, 정산 전용 계정으로 빈 행에 값만 적는다.
"""

import asyncio
import json
import os
import re
import time
from datetime import UTC, date, datetime, timedelta, timezone

import gspread
import requests
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from api import bolta
from api.google_sheets_writer import get_values, post_values_batch_update
from api.slack import download_file
from service.nippu import store
from service.nippu.extract import (
    MAX_FILE_BYTES,
    MAX_FILES,
    answer_after_issue,
    extract_invoice,
    file_block,
)
from service.nippu.invoice import (
    InvoiceError,
    build_issue_spec,
    build_preview,
    find_ledger_target,
    format_brn,
    items_of,
    ledger_rows,
    mode_label,
    validate,
    won,
)
from service.slack import is_slack_hosted_file

from .event_dedup import is_duplicate_event

KST = timezone(timedelta(hours=9))
# 발행은 되돌릴 수 없으니 "승인" 한 단어만 승인으로 본다 ("발행 진행해줘" 가 승인이 되지 않게)
APPROVE_RE = re.compile(r"^\s*(발행\s*)?승인\s*[.!]?\s*$")
REJECT_RE = re.compile(r"^\s*(반려|취소)\s*[.!]?\s*$")
STATUS_RE = re.compile(r"^\s*상태\s*[.!?]?\s*$")
# 승인 직후 바로 기다려 보는 횟수·간격 (연습 모드·빠른 전송은 여기서 끝난다)
FINISH_TRIES, FINISH_INTERVAL = 8, 15
NTS_WARN_AFTER = timedelta(hours=48)
PDF_GIVE_UP_AFTER = timedelta(hours=24)
SLACK_CHUNK = 3500

_names: dict[str, str] = {}


# ---------- 설정 (전부 env: 공개 저장소라 ID 를 코드에 두지 않는다) ----------
def invoice_channels() -> set[str]:
    return {c.strip() for c in os.environ["NIPPU_CHANNELS"].split(",") if c.strip()}


def admin_user() -> str:
    return os.environ["NIPPU_DM_USER"]


def is_live() -> bool:
    mode = os.environ["BOLTA_MODE"]
    if mode not in ("test", "live"):
        raise ValueError(f"BOLTA_MODE 는 test 또는 live: {mode}")
    return mode == "live"


def supplier() -> dict:
    """공급자(팀모노리스) 정보 -- 사업자번호·상호·대표자·담당 메일·주소·업태·종목"""
    return json.loads(os.environ["BOLTA_SUPPLIER_JSON"])


# ---------- 슬랙 ----------
async def post(client: AsyncWebClient, channel: str, thread_ts: str, text: str):
    for start in range(0, len(text), SLACK_CHUNK):
        await client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=text[start : start + SLACK_CHUNK]
        )


async def react(client: AsyncWebClient, event: dict, name: str, remove: str = "eyes"):
    """처리 표시를 바꾼다 (eyes → 결과)"""
    try:
        await client.reactions_remove(
            channel=event["channel"], timestamp=event["ts"], name=remove
        )
    except SlackApiError as error:
        # 처음 받을 때 붙인 eyes 가 없는 경우뿐이다(승인·반려 메시지 등)
        if error.response["error"] != "no_reaction":
            raise
    await client.reactions_add(
        channel=event["channel"], timestamp=event["ts"], name=name
    )


async def user_name(client: AsyncWebClient, user_id: str | None) -> str:
    if not user_id:
        return "알 수 없음"
    if user_id not in _names:
        user = (await client.users_info(user=user_id))["user"]
        _names[user_id] = (
            user["profile"].get("display_name") or user.get("real_name") or user_id
        )
    return _names[user_id]


async def clean(client: AsyncWebClient, text: str, bot_user_id: str) -> str:
    """봇 멘션을 지우고 사람 멘션은 @이름으로"""
    text = re.sub(rf"<@{bot_user_id}>\s*", "", text)
    for user_id in set(re.findall(r"<@(U\w+)>", text)):
        text = text.replace(f"<@{user_id}>", "@" + await user_name(client, user_id))
    return re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text).strip()


async def read_request_thread(
    client: AsyncWebClient, channel: str, thread_ts: str, bot_user_id: str
) -> tuple[str, list[dict]]:
    """스레드 전체 글과 첨부 블록"""
    lines, blocks = [], []
    pages = await client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
    async for page in pages:
        for message in page["messages"]:
            who = (
                "니뿌봇"
                if message.get("bot_id")
                else await user_name(client, message.get("user"))
            )
            when = datetime.fromtimestamp(float(message["ts"]), KST)
            text = await clean(client, message.get("text", ""), bot_user_id)
            lines.append(f"--- {who} ({when:%m/%d %H:%M})\n{text}")
            for file in message.get("files", []):
                lines.append(await _attach(client, file, blocks))
    return "\n".join(lines), blocks


async def _attach(client: AsyncWebClient, file: dict, blocks: list[dict]) -> str:
    name = file.get("name") or file.get("id", "?")
    if not is_slack_hosted_file(file):
        return f"(첨부: {name} — 슬랙 밖 파일이라 못 읽음)"
    if len(blocks) >= MAX_FILES or file.get("size", 0) > MAX_FILE_BYTES:
        return f"(첨부: {name} — 개수·크기 한도를 넘어 못 읽음)"
    data = await download_file(file["url_private_download"], client.token)
    block = file_block(name, data)
    if block is None:
        return f"(첨부: {name} — PDF·이미지가 아니라 못 읽음)"
    blocks.append(block)
    return f"(첨부: {name})"


def approve_hint() -> str:
    return (
        f"\n<@{admin_user()}> 맞으면 이 스레드에 `@nippu 승인`,"
        " 아니면 `@nippu 반려`라고 써 주세요."
    )


# ---------- 요청 → 미리보기 ----------
async def handle_request(
    client: AsyncWebClient, event: dict, thread_ts: str, bot_user_id: str
) -> None:
    channel = event["channel"]
    await client.reactions_add(channel=channel, timestamp=event["ts"], name="eyes")
    transcript, blocks = await read_request_thread(
        client, channel, thread_ts, bot_user_id
    )
    extracted = await extract_invoice(transcript, blocks)
    if not extracted.is_request:
        # 공지·안내 글에 태그된 경우 -- 답하지 않는다(10/12 안내 공지 사고)
        await client.reactions_remove(
            channel=channel, timestamp=event["ts"], name="eyes"
        )
        return
    if extracted.invoice is None:
        await post(
            client,
            channel,
            thread_ts,
            f"{extracted.note}\n\n발행 정보를 다 못 읽어서 미리보기를 만들지 않았어요."
            f" <@{admin_user()}>",
        )
        await react(client, event, "warning")
        return
    try:
        invoice = validate(extracted.invoice.model_dump())
    except InvoiceError as error:
        await post(
            client,
            channel,
            thread_ts,
            f"{extracted.note}\n\n읽은 정보가 이상해서 멈췄어요: {error}."
            f" <@{admin_user()}> 확인 부탁드려요.",
        )
        await react(client, event, "warning")
        return
    saved = await asyncio.to_thread(store.save_pending, channel, thread_ts, invoice)
    if saved is None:
        await post(client, channel, thread_ts, "이미 발행에 들어간 스레드예요.")
        await react(client, event, "warning")
        return
    live = is_live()
    duplicate = await asyncio.to_thread(
        store.recent_duplicate, invoice["identificationNumber"], invoice["total"], live
    )
    duplicate_on = (
        f"{duplicate['accepted_at'].astimezone(KST):%Y-%m-%d}" if duplicate else None
    )
    preview = build_preview(invoice, live, duplicate_on)
    await post(
        client, channel, thread_ts, f"{extracted.note}\n\n{preview}{approve_hint()}"
    )
    await react(client, event, "white_check_mark")


# ---------- 승인 → 발행 ----------
async def issue(client: AsyncWebClient, event: dict, thread_ts: str) -> None:
    channel = event["channel"]
    live = is_live()
    today = datetime.now(KST).date()
    # 볼타는 한 번 쓴 관리번호를 다시 받지 않는다 → 거절 후 재승인 때도 새 번호
    reference = (
        f"{'live' if live else 'test'}-{channel}-{thread_ts.replace('.', '')}"
        f"-{int(time.time())}"
    )
    pending = await asyncio.to_thread(store.get, channel, thread_ts)
    invoice = pending["invoice"]
    # 작성일자: 글에 적힌 날짜, 없으면 승인한 날
    issue_date = date.fromisoformat(invoice["date"]) if invoice["date"] else today
    row = await asyncio.to_thread(
        store.claim_for_issue, channel, thread_ts, reference, live, issue_date
    )
    if row is None:
        await post(
            client, channel, thread_ts, "승인할 대기 건이 없어요. 이미 처리 중이에요."
        )
        await react(client, event, "warning")
        return
    spec = build_issue_spec(row["invoice"], issue_date.isoformat(), supplier(), live)
    try:
        status, body = await asyncio.to_thread(
            bolta.post_tax_invoice_issue, spec, reference, live
        )
    except requests.RequestException as error:
        # 응답을 못 받음 -- 발행됐을 수도 있어 다시 보내지 않는다
        await asyncio.to_thread(store.mark_unknown, channel, thread_ts)
        await post(
            client,
            channel,
            thread_ts,
            "볼타 응답을 못 받았어요. 발행됐을 수도 있어서 다시 보내지 않았어요.\n"
            f"<@{admin_user()}> 이 스레드에 `@nippu 상태`라고 쓰시면 볼타에 처리 상태를"
            f" 물어볼게요. (요청 관리번호 `{reference}`, {type(error).__name__})",
        )
        await react(client, event, "warning")
        return
    if status != 200 or not (body or {}).get("issuanceKey"):
        await asyncio.to_thread(store.release_to_pending, channel, thread_ts)
        await post(
            client,
            channel,
            thread_ts,
            "발행이 거절됐어요. 아무것도 나가지 않았어요. 고친 뒤 다시 승인할 수 있어요.\n"
            f"`{json.dumps(body, ensure_ascii=False)[:400]}`",
        )
        await react(client, event, "x")
        return
    await accepted(client, event, channel, thread_ts, body["issuanceKey"])


async def accepted(
    client: AsyncWebClient,
    event: dict,
    channel: str,
    thread_ts: str,
    issuance_key: str,
) -> None:
    row = await asyncio.to_thread(store.mark_accepted, channel, thread_ts, issuance_key)
    print(f"[니뿌] 발행 접수 {issuance_key} live={row['live']}")
    await post(
        client,
        channel,
        thread_ts,
        "볼타가 접수했어요. 국세청 전송이 끝나면(보통 몇 분, 길면 몇 시간) "
        "이 스레드에 승인번호·PDF를 올리고 매출장에 적을게요.",
    )
    await react(client, event, "hourglass_flowing_sand")
    for _ in range(FINISH_TRIES):
        if await finish(client, row):
            await react(
                client, event, "white_check_mark", remove="hourglass_flowing_sand"
            )
            return
        await asyncio.sleep(FINISH_INTERVAL)


async def check_unknown(client: AsyncWebClient, event: dict, row: dict) -> None:
    """응답을 못 받은 건을 요청 관리번호로 조회한다 (하영님 "@nippu 상태")"""
    channel, thread_ts = row["channel_id"], row["thread_ts"]
    status, body = await asyncio.to_thread(
        bolta.get_tax_invoice_issue_status, row["client_reference_id"], row["live"]
    )
    issuance_key = (body or {}).get("issuanceKey") if status == 200 else None
    if issuance_key:
        await post(
            client, channel, thread_ts, "볼타에 접수돼 있었어요. 이어서 마무리할게요."
        )
        await accepted(client, event, channel, thread_ts, issuance_key)
        return
    await post(
        client,
        channel,
        thread_ts,
        f"볼타 처리 상태 (HTTP {status}):\n"
        f"`{json.dumps(body, ensure_ascii=False)[:400]}`\n"
        "접수 기록이 없으면 볼타 화면에서도 확인한 뒤 새 스레드로 다시 요청해 주세요.",
    )
    await react(client, event, "warning")


# ---------- 마무리 (국세청 전송 완료 후) ----------
async def finish(client: AsyncWebClient, row: dict) -> bool:
    """국세청 승인번호가 나왔으면 알림·매출장·PDF 를 하고 True"""
    channel, thread_ts, live = row["channel_id"], row["thread_ts"], row["live"]
    status, got = await asyncio.to_thread(
        bolta.get_tax_invoice, row["issuance_key"], live
    )
    nts = (got or {}).get("ntsTransactionId") if status == 200 else None
    if not nts:
        if datetime.now(UTC) - row["accepted_at"] > NTS_WARN_AFTER and (
            await asyncio.to_thread(store.claim_flag, channel, thread_ts, "warned")
        ):
            await post(
                client,
                channel,
                thread_ts,
                f"<@{admin_user()}> 접수 후 48시간이 지나도 국세청 전송이 안 끝났어요. "
                "볼타 발행 내역에서 상태(발행실패 등)를 확인해 주세요.",
            )
        return False
    invoice, issue_date = row["invoice"], row["issue_date"].isoformat()
    if await asyncio.to_thread(store.claim_flag, channel, thread_ts, "notified"):
        items = items_of(invoice)
        supply = sum(i["supply"] for i in items)
        tax = sum(i["tax"] for i in items)
        await post(
            client,
            channel,
            thread_ts,
            f"✅ 국세청 전송 완료 — {mode_label(live)}\n"
            f"• {invoice['organizationName']} ({format_brn(invoice['identificationNumber'])})"
            f" · 합계 {won(invoice['total'])} (공급가 {won(supply)} + 세액 {won(tax)})\n"
            f"• 작성일자 {issue_date}\n• 국세청 승인번호: {nts}",
        )
    if await asyncio.to_thread(store.claim_flag, channel, thread_ts, "ledger_tried"):
        await record_ledger(client, channel, thread_ts, invoice, issue_date, live)
    await asyncio.to_thread(store.mark_done, channel, thread_ts, nts)
    print(f"[니뿌] 마무리 {row['issuance_key']} {nts}")
    await attach_pdf(client, row)
    return True


async def record_ledger(
    client: AsyncWebClient,
    channel: str,
    thread_ts: str,
    invoice: dict,
    issue_date: str,
    live: bool,
) -> None:
    """매출장 발행분 맨 아래 빈 행에 값만 적는다 (행 삽입 안 함, 9/10 사고)"""
    rows = ledger_rows(invoice, issue_date)
    if not live:
        lines = [
            f"• {r[0]} | {r[1]} | {r[2]} | {r[3]:,} × {r[4]:,} | 공급가 {r[5]:,}"
            f" · 세액 {r[6]:,} | {r[8] or '(분류 비움)'} / {r[9] or '-'}"
            for r in rows
        ]
        await post(
            client,
            channel,
            thread_ts,
            "🧪 연습 모드라 매출장에는 적지 않았어요. 실제 발행이면 이렇게 적어요:\n"
            + "\n".join(lines),
        )
        return
    sheet_id, tab = os.environ["NIPPU_LEDGER_SHEET_ID"], os.environ["NIPPU_LEDGER_TAB"]
    try:
        values = (
            await asyncio.to_thread(get_values, sheet_id, f"'{tab}'!A1:C400")
        ).get("values", [])
        target = find_ledger_target(values, len(rows))
        last = target + len(rows) - 1
        await asyncio.to_thread(
            post_values_batch_update,
            sheet_id,
            [
                {
                    "range": f"'{tab}'!A{target}:G{last}",
                    "values": [r[:7] for r in rows],
                },
                {
                    "range": f"'{tab}'!I{target}:J{last}",
                    "values": [r[8:] for r in rows],
                },
            ],
        )
    except (
        gspread.exceptions.GSpreadException,
        requests.RequestException,
        InvoiceError,
    ) as error:
        # 발행은 이미 끝났다. 매출장만 사람이 적으면 되므로 알리고 넘어간다
        await post(
            client,
            channel,
            thread_ts,
            f"매출장 기록은 못 했어요 (`{str(error)[:150]}`). <@{admin_user()}> 직접 적어 주세요.",
        )
        return
    note = (
        ""
        if all(r[8] for r in rows)
        else f" 분류(I·J) 빈칸이 있어요 — <@{admin_user()}> 골라 주세요."
    )
    span = f"{target}~{last}" if last > target else f"{target}"
    await post(client, channel, thread_ts, f"📒 매출장 {span}행에 적었어요.{note}")


async def attach_pdf(client: AsyncWebClient, row: dict) -> None:
    """볼타 PDF 를 받아 스레드에 올린다. 주소는 5분 뒤 만료되니 받아서 올린다"""
    channel, thread_ts = row["channel_id"], row["thread_ts"]
    if not await asyncio.to_thread(store.claim_pdf, channel, thread_ts):
        return
    _, got = await asyncio.to_thread(
        bolta.get_tax_invoice_pdf, row["issuance_key"], row["live"]
    )
    if (got or {}).get("status") != "READY" or not got.get("downloadUrl"):
        # 승인번호 직후엔 아직 만드는 중인 경우가 흔하다 -- 다음 마무리 때 다시
        if datetime.now(UTC) - row["accepted_at"] > PDF_GIVE_UP_AFTER:
            await asyncio.to_thread(store.set_pdf_state, channel, thread_ts, "gave_up")
            await post(
                client,
                channel,
                thread_ts,
                "PDF가 하루가 지나도 준비가 안 돼서 그만 기다려요. 볼타에서 받아 주세요.",
            )
            return
        await asyncio.to_thread(store.set_pdf_state, channel, thread_ts, "waiting")
        return
    name = got.get("filename") or f"{row['issuance_key']}.pdf"
    try:
        response = await asyncio.to_thread(requests.get, got["downloadUrl"], timeout=60)
        response.raise_for_status()
        await client.files_upload_v2(
            channel=channel,
            thread_ts=thread_ts,
            content=response.content,
            filename=name,
            initial_comment=(
                None if row["live"] else "🧪 연습 모드라 볼타 견본 PDF예요."
            ),
        )
    except (requests.RequestException, SlackApiError) as error:
        # 업로드 도중 실패하면 다시 올리지 않는다 (중복 업로드보다 알리는 편이 낫다)
        await asyncio.to_thread(store.set_pdf_state, channel, thread_ts, "failed")
        await post(
            client,
            channel,
            thread_ts,
            f"PDF를 올리지 못했어요 (`{str(error)[:120]}`). 볼타에서 받아 주세요.",
        )
        return
    await asyncio.to_thread(store.set_pdf_state, channel, thread_ts, "posted")


async def finish_unfinished(client: AsyncWebClient) -> None:
    """국세청 승인번호·PDF 를 기다리는 건을 마무리한다 (스케줄러가 1분마다)"""
    for row in await asyncio.to_thread(store.list_unfinished):
        if row["status"] == "accepted":
            await finish(client, row)
        else:
            await attach_pdf(client, row)


# ---------- 발행 끝난 스레드 ----------
async def answer_issued(
    client: AsyncWebClient, event: dict, row: dict, bot_user_id: str
) -> None:
    channel, thread_ts = row["channel_id"], row["thread_ts"]
    invoice = row["invoice"]
    transcript, _ = await read_request_thread_text(
        client, channel, thread_ts, bot_user_id
    )
    record = (
        f"받는 곳: {invoice['organizationName']} · 합계 {won(invoice['total'])} · "
        f"작성일자 {row['issue_date']} · 국세청 승인번호 {row['nts_transaction_id'] or '(전송 중)'}"
    )
    answer = await answer_after_issue(transcript, record)
    if not answer:
        answer = (
            f"제가 답하기 어려운 내용이에요. <@{admin_user()}>께 직접 여쭤봐 주세요."
        )
    await post(client, channel, thread_ts, answer)


async def read_request_thread_text(
    client: AsyncWebClient, channel: str, thread_ts: str, bot_user_id: str
) -> tuple[str, list]:
    """첨부는 내려받지 않고 글만 (발행 뒤 질문에는 첨부가 필요 없다)"""
    lines = []
    pages = await client.conversations_replies(channel=channel, ts=thread_ts, limit=200)
    async for page in pages:
        for message in page["messages"]:
            who = (
                "니뿌봇"
                if message.get("bot_id")
                else await user_name(client, message.get("user"))
            )
            text = await clean(client, message.get("text", ""), bot_user_id)
            lines.append(f"--- {who}\n{text}")
    return "\n".join(lines), []


# ---------- 갈래 ----------
async def dispatch(client: AsyncWebClient, event: dict, bot_user_id: str) -> None:
    channel = event["channel"]
    thread_ts = event.get("thread_ts") or event["ts"]
    text = await clean(client, event.get("text", ""), bot_user_id)
    is_admin = event.get("user") == admin_user()
    row = await asyncio.to_thread(store.get, channel, thread_ts)
    status = row["status"] if row else None
    decision = APPROVE_RE.match(text) or REJECT_RE.match(text)

    if status == "pending" and decision:
        if not is_admin:
            await post(
                client,
                channel,
                thread_ts,
                f"계산서 발행 승인은 <@{admin_user()}>만 할 수 있어요.",
            )
            await react(client, event, "no_entry_sign")
        elif REJECT_RE.match(text):
            await asyncio.to_thread(store.cancel, channel, thread_ts)
            await post(client, channel, thread_ts, "발행하지 않고 취소했어요.")
            await react(client, event, "white_check_mark")
        else:
            await issue(client, event, thread_ts)
        return
    if status in ("accepted", "done"):
        if decision:
            await post(
                client,
                channel,
                thread_ts,
                f"이 글은 이미 발행했어요 ({won(row['total'])}). 다시 발행하지 않아요.\n"
                f"고쳐야 하면 수정세금계산서로 처리해야 해서 <@{admin_user()}>께 직접 요청해 주세요.",
            )
            await react(client, event, "warning")
        else:
            await answer_issued(client, event, row, bot_user_id)
        return
    if status == "unknown":
        if is_admin and STATUS_RE.match(text):
            await check_unknown(client, event, row)
        else:
            await post(
                client,
                channel,
                thread_ts,
                "볼타 응답을 못 받은 건이라 다시 발행하지 않아요."
                f" <@{admin_user()}> `@nippu 상태`로 확인해 주세요.",
            )
        return
    if status == "issuing":
        await post(client, channel, thread_ts, "지금 발행하는 중이에요.")
        return
    await handle_request(client, event, thread_ts, bot_user_id)


def register_nippu_handlers(app_nippu) -> None:
    """니뿌봇 이벤트 핸들러를 등록한다."""

    @app_nippu.event("app_mention")
    async def app_mention_nippu(body, context, client):
        if is_duplicate_event(body):
            return
        event = body["event"]
        if event.get("bot_id"):
            return
        if event["channel"] not in invoice_channels():
            # 증빙 확인 채널(하영님 PC 의 nippu_channel.py)은 아직 옮기지 않았다
            print(f"[니뿌] 계산서 채널이 아닌 멘션 무시: {event['channel']}")
            return
        await dispatch(client, event, context["bot_user_id"])
