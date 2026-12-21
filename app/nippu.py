import asyncio
import json
import os
import re
import time
from datetime import UTC, datetime, timedelta, timezone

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
APPROVE_RE = re.compile(r"^\s*(발행\s*)?승인\s*[.!]?\s*$")
REJECT_RE = re.compile(r"^\s*(반려|취소)\s*[.!]?\s*$")
STATUS_RE = re.compile(r"^\s*상태\s*[.!?]?\s*$")
FINISH_TRIES, FINISH_INTERVAL = 8, 15
NTS_WARN_AFTER = timedelta(hours=48)
PDF_GIVE_UP_AFTER = timedelta(hours=24)
SLACK_CHUNK = 3500
ISSUING_STALE_AFTER = timedelta(minutes=2)

_names: dict[str, str] = {}
_ledger_lock = asyncio.Lock()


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
    return json.loads(os.environ["BOLTA_SUPPLIER_JSON"])


async def post(client: AsyncWebClient, channel: str, thread_ts: str, text: str):
    for start in range(0, len(text), SLACK_CHUNK):
        await client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=text[start : start + SLACK_CHUNK]
        )


async def react(client: AsyncWebClient, event: dict, name: str, remove: str = "eyes"):
    try:
        await client.reactions_remove(
            channel=event["channel"], timestamp=event["ts"], name=remove
        )
    except SlackApiError as error:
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
    text = re.sub(rf"<@{bot_user_id}>\s*", "", text)
    for user_id in set(re.findall(r"<@(U\w+)>", text)):
        text = text.replace(f"<@{user_id}>", "@" + await user_name(client, user_id))
    return re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text).strip()


async def read_request_thread(
    client: AsyncWebClient, channel: str, thread_ts: str, bot_user_id: str
) -> tuple[str, list[dict]]:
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
    block = await asyncio.to_thread(file_block, name, data)
    if block is None:
        return f"(첨부: {name} — PDF·이미지가 아니라 못 읽음)"
    blocks.append(block)
    return f"(첨부: {name})"


def approve_hint() -> str:
    return (
        f"\n<@{admin_user()}> 맞으면 이 스레드에 `@nippu 승인`,"
        " 아니면 `@nippu 반려`라고 써 주세요."
    )


def sanitize(text: str) -> str:
    return re.sub(r"<[!@#][^>]*>", "", text).strip()


def quoted(text: str) -> str:
    return "\n".join(f"> {line}" for line in sanitize(text).splitlines() if line)


def sheet_text(value):
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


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
        await client.reactions_remove(
            channel=channel, timestamp=event["ts"], name="eyes"
        )
        return
    if extracted.invoice is None:
        await post(
            client,
            channel,
            thread_ts,
            f"발행 정보를 다 못 읽어서 미리보기를 만들지 않았어요. <@{admin_user()}>\n"
            f"{quoted(extracted.note)}",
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
            f"읽은 정보가 이상해서 멈췄어요: {sanitize(str(error))}."
            f" <@{admin_user()}> 확인 부탁드려요.\n{quoted(extracted.note)}",
        )
        await react(client, event, "warning")
        return
    invoice["uncertain"] = [sanitize(u) for u in invoice["uncertain"]]
    live = is_live()
    saved = await asyncio.to_thread(
        store.save_pending, channel, thread_ts, invoice, live
    )
    if saved is None:
        await post(client, channel, thread_ts, "이미 발행에 들어간 스레드예요.")
        await react(client, event, "warning")
        return
    duplicate = await asyncio.to_thread(
        store.recent_duplicate,
        invoice["identificationNumber"],
        invoice["total"],
        live,
        channel,
        thread_ts,
    )
    duplicate_on = (
        f"{duplicate['seen_at'].astimezone(KST):%Y-%m-%d}" if duplicate else None
    )
    preview = build_preview(invoice, live, duplicate_on)
    response = await client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=f"{preview}{approve_hint()}\n\n읽은 근거:\n{quoted(extracted.note)}",
    )
    await asyncio.to_thread(
        store.set_preview, channel, thread_ts, saved["revision"], response["ts"]
    )
    await react(client, event, "white_check_mark")


async def issue(client: AsyncWebClient, event: dict, thread_ts: str) -> None:
    channel = event["channel"]
    live = is_live()
    reference = (
        f"{'live' if live else 'test'}-{channel}-{thread_ts.replace('.', '')}"
        f"-{int(time.time())}"
    )
    row = await asyncio.to_thread(
        store.claim_for_issue,
        channel,
        thread_ts,
        reference,
        live,
        event["ts"],
        datetime.now(KST).date(),
    )
    if row is None:
        await post(
            client, channel, thread_ts, await refusal_reason(channel, thread_ts, live)
        )
        await react(client, event, "warning")
        return
    spec = build_issue_spec(
        row["invoice"], row["issue_date"].isoformat(), supplier(), live
    )
    try:
        status, body = await asyncio.to_thread(
            bolta.post_tax_invoice_issue, spec, reference, live
        )
    except Exception as error:
        await asyncio.to_thread(store.mark_unknown, channel, thread_ts)
        await post_unknown(client, event, thread_ts, reference, type(error).__name__)
        if not isinstance(error, requests.RequestException):
            raise
        return
    if 400 <= status < 500:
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
    issuance_key = (body or {}).get("issuanceKey") if status == 200 else None
    if not issuance_key:
        await asyncio.to_thread(store.mark_unknown, channel, thread_ts)
        await post_unknown(client, event, thread_ts, reference, f"HTTP {status}")
        return
    await accepted(client, event, channel, thread_ts, issuance_key)


async def refusal_reason(channel: str, thread_ts: str, live: bool) -> str:
    row = await asyncio.to_thread(store.get, channel, thread_ts)
    if row is None or row["status"] != "pending":
        return "승인할 대기 건이 없어요. 이미 처리 중이에요."
    if row["live"] != live:
        return (
            "미리보기를 만든 뒤 발행 모드(연습/실제)가 바뀌었어요. 발행하지 않았어요.\n"
            "이 스레드에 다시 태그해서 미리보기를 새로 받은 뒤 승인해 주세요."
        )
    return (
        "가장 최근 미리보기보다 먼저 쓴 승인이에요. 발행하지 않았어요.\n"
        "맨 아래 미리보기를 확인하고 다시 승인해 주세요."
    )


async def post_unknown(
    client: AsyncWebClient, event: dict, thread_ts: str, reference: str, cause: str
) -> None:
    await post(
        client,
        event["channel"],
        thread_ts,
        "볼타 응답을 확실히 받지 못했어요. 발행됐을 수도 있어서 다시 보내지 않았어요.\n"
        f"<@{admin_user()}> 이 스레드에 `@nippu 상태`라고 쓰시면 볼타에 처리 상태를"
        f" 물어볼게요. (요청 관리번호 `{reference}`, {cause})",
    )
    await react(client, event, "warning")


async def accepted(
    client: AsyncWebClient,
    event: dict,
    channel: str,
    thread_ts: str,
    issuance_key: str,
) -> None:
    print(f"[니뿌] 발행 접수 {channel}:{thread_ts} {issuance_key}")
    row = await asyncio.to_thread(store.mark_accepted, channel, thread_ts, issuance_key)
    if row is None:
        await post(client, channel, thread_ts, "이미 접수 처리된 건이에요.")
        return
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


async def check_status(client: AsyncWebClient, event: dict, row: dict) -> None:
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
    if status == 400:
        await asyncio.to_thread(store.release_to_pending, channel, thread_ts)
        await post(
            client,
            channel,
            thread_ts,
            "볼타에 이 요청의 접수 기록이 없어요. 발행되지 않았어요.\n"
            f"`{json.dumps(body, ensure_ascii=False)[:300]}`\n"
            "볼타 화면에서도 없는지 확인한 뒤, 맞으면 다시 승인해 주세요.",
        )
        await react(client, event, "warning")
        return
    await post(
        client,
        channel,
        thread_ts,
        f"볼타 처리 상태를 알 수 없어요 (HTTP {status}). 잠시 뒤 다시 물어봐 주세요.\n"
        f"`{json.dumps(body, ensure_ascii=False)[:300]}`",
    )
    await react(client, event, "warning")


async def finish(client: AsyncWebClient, row: dict) -> bool:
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
    rows = [[sheet_text(value) for value in r] for r in rows]
    try:
        async with _ledger_lock:
            sheet_id = os.environ["NIPPU_LEDGER_SHEET_ID"]
            tab = os.environ["NIPPU_LEDGER_TAB"]
            values = (
                await asyncio.to_thread(get_values, sheet_id, f"'{tab}'!A:C")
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
    except Exception as error:
        await post(
            client,
            channel,
            thread_ts,
            f"매출장 기록은 못 했어요 (`{type(error).__name__}: {str(error)[:150]}`)."
            f" <@{admin_user()}> 직접 적어 주세요.",
        )
        raise
    note = (
        ""
        if all(r[8] for r in rows)
        else f" 분류(I·J) 빈칸이 있어요 — <@{admin_user()}> 골라 주세요."
    )
    span = f"{target}~{last}" if last > target else f"{target}"
    await post(client, channel, thread_ts, f"📒 매출장 {span}행에 적었어요.{note}")


async def attach_pdf(client: AsyncWebClient, row: dict) -> None:
    channel, thread_ts = row["channel_id"], row["thread_ts"]
    _, got = await asyncio.to_thread(
        bolta.get_tax_invoice_pdf, row["issuance_key"], row["live"]
    )
    if (got or {}).get("status") != "READY" or not got.get("downloadUrl"):
        if datetime.now(UTC) - row["accepted_at"] > PDF_GIVE_UP_AFTER and (
            await asyncio.to_thread(store.claim_pdf, channel, thread_ts)
        ):
            await asyncio.to_thread(store.set_pdf_state, channel, thread_ts, "gave_up")
            await post(
                client,
                channel,
                thread_ts,
                "PDF가 하루가 지나도 준비가 안 돼서 그만 기다려요. 볼타에서 받아 주세요.",
            )
        return
    if not await asyncio.to_thread(store.claim_pdf, channel, thread_ts):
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
    errors = []
    for row in await asyncio.to_thread(store.list_unfinished):
        try:
            if row["status"] == "accepted":
                await finish(client, row)
            else:
                await attach_pdf(client, row)
        except Exception as error:
            print(
                f"[니뿌] 마무리 실패 {row['channel_id']}:{row['thread_ts']} {error!r}"
            )
            errors.append(error)
    if errors:
        raise ExceptionGroup("니뿌 마무리 실패", errors)


async def answer_issued(
    client: AsyncWebClient, event: dict, row: dict, bot_user_id: str
) -> None:
    channel, thread_ts = row["channel_id"], row["thread_ts"]
    invoice = row["invoice"]
    transcript, _ = await read_request_thread_text(
        client, channel, thread_ts, bot_user_id
    )
    nts = row["nts_transaction_id"] or (
        "(이전 기록이라 저장 안 됨)" if invoice.get("imported") else "(전송 중)"
    )
    record = (
        f"받는 곳: {invoice['organizationName']} · 합계 {won(invoice['total'])} · "
        f"작성일자 {row['issue_date']} · 국세청 승인번호 {nts}"
    )
    answer = sanitize(await answer_after_issue(transcript, record))
    if not answer:
        answer = (
            f"제가 답하기 어려운 내용이에요. <@{admin_user()}>께 직접 여쭤봐 주세요."
        )
    await post(client, channel, thread_ts, answer)


async def read_request_thread_text(
    client: AsyncWebClient, channel: str, thread_ts: str, bot_user_id: str
) -> tuple[str, list]:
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
    stale = status == "issuing" and (
        datetime.now(UTC) - row["updated_at"] > ISSUING_STALE_AFTER
    )
    if status == "unknown" or stale:
        if is_admin and STATUS_RE.match(text):
            await check_status(client, event, row)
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

    @app_nippu.event("app_mention")
    async def app_mention_nippu(body, context, client):
        if is_duplicate_event(body):
            return
        event = body["event"]
        if event.get("bot_id"):
            return
        if event["channel"] not in invoice_channels():
            print(f"[니뿌] 계산서 채널이 아닌 멘션 무시: {event['channel']}")
            return
        await dispatch(client, event, context["bot_user_id"])
