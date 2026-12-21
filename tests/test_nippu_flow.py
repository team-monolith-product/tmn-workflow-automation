import asyncio
import itertools
import json
import os
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import requests
from psycopg import sql
from psycopg.conninfo import make_conninfo

import app.nippu as nippu
from service.db import connect
from service.nippu import store
from service.nippu.extract import Extracted, InvoiceFields

CHANNEL, THREAD, ADMIN, OTHER, BOT = "C_INV", "100.1", "U_ADMIN", "U_OTHER", "U_BOT"
_clock = itertools.count(200)


def next_ts() -> str:
    return f"{next(_clock)}.000100"


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("NIPPU_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("NIPPU_TEST_DATABASE_URL이 필요합니다")
    schema = "nippu_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        monkeypatch.setenv(
            "KNOWLEDGE_DATABASE_URL",
            make_conninfo(dsn, options=f"-c search_path={schema}"),
        )
        try:
            with connect() as conn:
                conn.execute(
                    (
                        Path(__file__).resolve().parents[1]
                        / "migrations/knowledge/010_nippu_invoice.sql"
                    ).read_text()
                )
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


class FakeSlack:
    token = "xoxb-fake"

    def __init__(self):
        self.posts: list[str] = []
        self.reactions: list[str] = []
        self.uploads: list[str] = []

    async def chat_postMessage(self, channel, thread_ts, text):
        self.posts.append(text)
        return {"ts": next_ts()}

    async def reactions_add(self, channel, timestamp, name):
        self.reactions.append(name)

    async def reactions_remove(self, channel, timestamp, name):
        pass

    async def users_info(self, user):
        return {"user": {"profile": {"display_name": user}}}

    async def conversations_replies(self, channel, ts, limit):
        async def pages():
            yield {"messages": [{"ts": THREAD, "user": OTHER, "text": "계산서 부탁"}]}

        return pages()

    async def files_upload_v2(self, **kwargs):
        self.uploads.append(kwargs["filename"])


class FakeBolta:
    def __init__(self, issue_result=(200, {"issuanceKey": "IK1"})):
        self.issue_result = issue_result
        self.issued: list[dict] = []
        self.nts: str | None = "NTS-1"

    def post_tax_invoice_issue(self, spec, reference, live):
        self.issued.append({"spec": spec, "reference": reference, "live": live})
        if isinstance(self.issue_result, Exception):
            raise self.issue_result
        return self.issue_result

    def get_tax_invoice(self, issuance_key, live):
        return 200, {"ntsTransactionId": self.nts}

    def get_tax_invoice_pdf(self, issuance_key, live):
        return 200, {"status": "PENDING"}

    def get_tax_invoice_issue_status(self, reference, live):
        return 200, {"issuanceKey": "IK1"}


def fake_extracted(**overrides) -> Extracted:
    fields = {
        "identificationNumber": "1234567890",
        "organizationName": "가나중학교",
        "representativeName": "홍길동",
        "address": None,
        "businessType": None,
        "businessItem": None,
        "email": "school@example.com",
        "itemName": "코들 Pro Plan 학교용 / 한 학기, 1명",
        "quantity": 100,
        "unitPrice": None,
        "total": 1_100_000,
        "date": None,
        "items": None,
        "uncertain": [],
        **overrides,
    }
    return Extracted(
        is_request=True, note="등록증에서 읽음", invoice=InvoiceFields(**fields)
    )


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NIPPU_DM_USER", ADMIN)
    monkeypatch.setenv("NIPPU_CHANNELS", CHANNEL)
    monkeypatch.setenv("BOLTA_MODE", "test")
    monkeypatch.setenv("BOLTA_SUPPLIER_JSON", json.dumps({"identificationNumber": "0"}))
    monkeypatch.setattr(nippu, "FINISH_INTERVAL", 0)
    bolta = FakeBolta()
    monkeypatch.setattr(nippu, "bolta", bolta)

    async def extract(transcript, blocks):
        return fake_extracted()

    monkeypatch.setattr(nippu, "extract_invoice", extract)
    return bolta


def mention(user: str, text: str, ts: str | None = None) -> dict:
    return {
        "channel": CHANNEL,
        "thread_ts": THREAD,
        "ts": ts or next_ts(),
        "user": user,
        "text": f"<@{BOT}> {text}",
    }


def run(slack, event):
    asyncio.run(nippu.dispatch(slack, event, BOT))


def test_request_preview_then_admin_approves_once(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    assert "발행 미리보기" in slack.posts[-1]
    assert "연습 모드" in slack.posts[-1]
    assert store.get(CHANNEL, THREAD)["status"] == "pending"

    run(slack, mention(OTHER, "승인"))
    assert "만 할 수 있어요" in slack.posts[-1]
    assert env.issued == []

    run(slack, mention(ADMIN, "승인"))
    assert len(env.issued) == 1
    issued = env.issued[0]
    assert issued["live"] is False
    assert issued["spec"]["supplied"]["managers"] == [{"email": "test@example.com"}]
    row = store.get(CHANNEL, THREAD)
    assert row["status"] == "done"
    assert row["nts_transaction_id"] == "NTS-1"
    assert any("국세청 전송 완료" in p for p in slack.posts)
    assert any("연습 모드라 매출장에는 적지 않았어요" in p for p in slack.posts)

    run(slack, mention(ADMIN, "승인"))
    assert len(env.issued) == 1
    assert "이미 발행했어요" in slack.posts[-1]


def claim(reference: str, live: bool = False, approval_ts: str = "999.0"):
    return store.claim_for_issue(
        CHANNEL, THREAD, reference, live, approval_ts, date(2026, 12, 21)
    )


def test_claim_lets_only_one_approval_through(database, env):
    saved = store.save_pending(
        CHANNEL, THREAD, {"identificationNumber": "1", "total": 1}, False
    )
    store.set_preview(CHANNEL, THREAD, saved["revision"], "300.0")
    claims = [claim(f"ref-{i}") for i in range(2)]
    assert claims[0] is not None
    assert claims[0]["issue_date"] == date(2026, 12, 21)
    assert claims[1] is None
    assert (
        store.save_pending(
            CHANNEL, THREAD, {"identificationNumber": "2", "total": 2}, False
        )
        is None
    )


def test_claim_needs_latest_preview_and_same_mode(database, env):
    saved = store.save_pending(
        CHANNEL, THREAD, {"identificationNumber": "1", "total": 1}, False
    )
    assert claim("no-preview") is None
    store.set_preview(CHANNEL, THREAD, saved["revision"], "300.0")
    assert claim("before-preview", approval_ts="299.9") is None
    assert claim("other-mode", live=True) is None
    newer = store.save_pending(
        CHANNEL, THREAD, {"identificationNumber": "9", "total": 9}, False
    )
    assert claim("superseded") is None
    assert not store.set_preview(CHANNEL, THREAD, saved["revision"], "301.0")
    assert store.set_preview(CHANNEL, THREAD, newer["revision"], "302.0")
    row = claim("ok")
    assert row["invoice"]["identificationNumber"] == "9"


def test_reject_then_request_again(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "반려"))
    assert store.get(CHANNEL, THREAD)["status"] == "cancelled"
    run(slack, mention(OTHER, "다시 봐 주세요"))
    assert store.get(CHANNEL, THREAD)["status"] == "pending"
    assert env.issued == []


def test_bolta_refusal_returns_to_pending(database, env):
    env.issue_result = (400, {"code": "INVALID_REQUEST"})
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    row = store.get(CHANNEL, THREAD)
    assert row["status"] == "pending"
    assert row["client_reference_id"] is None
    assert "거절" in slack.posts[-1]


def test_lost_response_is_not_resent_until_status_check(database, env):
    env.issue_result = requests.ConnectionError("끊김")
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"
    assert "다시 보내지 않았어요" in slack.posts[-1]

    run(slack, mention(ADMIN, "승인"))
    assert len(env.issued) == 1
    run(slack, mention(OTHER, "상태"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"

    run(slack, mention(ADMIN, "상태"))
    assert store.get(CHANNEL, THREAD)["status"] == "done"
    assert len(env.issued) == 1


def test_waits_for_nts_then_scheduler_finishes(database, env):
    env.nts = None
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    assert store.get(CHANNEL, THREAD)["status"] == "accepted"
    assert not any("국세청 전송 완료" in p for p in slack.posts)

    env.nts = "NTS-9"
    asyncio.run(nippu.finish_unfinished(slack))
    asyncio.run(nippu.finish_unfinished(slack))
    assert store.get(CHANNEL, THREAD)["status"] == "done"
    assert sum("국세청 전송 완료" in p for p in slack.posts) == 1


def test_duplicate_warning_and_import(database, env):
    store.import_issued(
        {
            "ts": datetime.now(UTC).timestamp() - 86400,
            "thread": "C_OLD:1.1",
            "issuanceKey": "OLD",
            "ref": "test-old",
            "live": False,
            "identificationNumber": "1234567890",
            "organizationName": "가나중학교",
            "total": 1_100_000,
            "date": "2026-12-20",
            "itemName": "x",
        }
    )
    assert store.get("C_OLD", "1.1")["status"] == "done"
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    assert "이미 발행했어요" in slack.posts[-1]


def test_nts_warning_after_48_hours(database, env):
    env.nts = None
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    with connect() as conn:
        conn.execute(
            "UPDATE nippu_invoice SET accepted_at = %s",
            (datetime.now(UTC) - timedelta(hours=49),),
        )
    asyncio.run(nippu.finish_unfinished(slack))
    asyncio.run(nippu.finish_unfinished(slack))
    assert sum("48시간" in p for p in slack.posts) == 1


def test_pdf_posted_once_when_ready(database, env, monkeypatch):
    env.get_tax_invoice_pdf = lambda key, live: (
        200,
        {
            "status": "READY",
            "downloadUrl": "https://example.com/x.pdf",
            "filename": "a.pdf",
        },
    )

    class Response:
        content = b"%PDF"

        def raise_for_status(self):
            pass

    monkeypatch.setattr(nippu.requests, "get", lambda url, timeout: Response())
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    asyncio.run(nippu.finish_unfinished(slack))
    assert slack.uploads == ["a.pdf"]
    assert store.get(CHANNEL, THREAD)["pdf_state"] == "posted"


def test_mode_change_after_preview_blocks_issue(database, env, monkeypatch):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    monkeypatch.setenv("BOLTA_MODE", "live")
    run(slack, mention(ADMIN, "승인"))
    assert env.issued == []
    assert "발행 모드" in slack.posts[-1]
    assert store.get(CHANNEL, THREAD)["status"] == "pending"


def test_approval_older_than_latest_preview_is_refused(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    stale_approval = mention(ADMIN, "승인")
    run(slack, mention(OTHER, "메일 바꿔 주세요"))
    run(slack, stale_approval)
    assert env.issued == []
    assert "가장 최근 미리보기" in slack.posts[-1]
    run(slack, mention(ADMIN, "승인"))
    assert len(env.issued) == 1


@pytest.mark.parametrize("result", [(502, {"code": "BAD_GATEWAY"}), (200, {})])
def test_server_error_or_missing_key_is_unknown(database, env, result):
    env.issue_result = result
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"
    run(slack, mention(ADMIN, "승인"))
    assert len(env.issued) == 1


def test_status_check_without_record_allows_reapproval(database, env):
    env.issue_result = requests.Timeout("느림")
    env.get_tax_invoice_issue_status = lambda reference, live: (
        400,
        {"code": "INVALID_REQUEST"},
    )
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))
    run(slack, mention(ADMIN, "상태"))
    assert store.get(CHANNEL, THREAD)["status"] == "pending"
    env.issue_result = (200, {"issuanceKey": "IK2"})
    run(slack, mention(ADMIN, "승인"))
    assert store.get(CHANNEL, THREAD)["issuance_key"] == "IK2"


def test_unexpected_error_while_sending_marks_unknown(database, env):
    env.issue_result = KeyError("BOLTA_TEST_KEY")
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    with pytest.raises(KeyError):
        run(slack, mention(ADMIN, "승인"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"


def test_stuck_issuing_can_be_checked_by_admin(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    claim_row = store.claim_for_issue(
        CHANNEL, THREAD, "ref-stuck", False, "999999.0", date(2026, 12, 21)
    )
    assert claim_row is not None
    run(slack, mention(ADMIN, "상태"))
    assert "발행하는 중" in slack.posts[-1]
    with connect() as conn:
        conn.execute(
            "UPDATE nippu_invoice SET updated_at = %s",
            (datetime.now(UTC) - timedelta(minutes=5),),
        )
    run(slack, mention(ADMIN, "상태"))
    assert store.get(CHANNEL, THREAD)["status"] == "done"


def test_scheduler_failure_on_one_row_does_not_block_others(database, env):
    env.nts = None
    slack = FakeSlack()
    for thread, key in (("100.1", "IK1"), ("100.5", "IK3")):
        env.issue_result = (200, {"issuanceKey": key})
        event = mention(OTHER, "", thread)
        event["thread_ts"] = thread
        run(slack, event)
        approval = mention(ADMIN, "승인")
        approval["thread_ts"] = thread
        run(slack, approval)

    def flaky(issuance_key, live):
        if issuance_key == "IK1":
            raise requests.Timeout("느림")
        return 200, {"ntsTransactionId": "NTS-2"}

    env.get_tax_invoice = flaky
    with pytest.raises(ExceptionGroup):
        asyncio.run(nippu.finish_unfinished(slack))
    assert store.get(CHANNEL, "100.5")["status"] == "done"
    assert store.get(CHANNEL, "100.1")["status"] == "accepted"


def test_pdf_lookup_error_leaves_pdf_retryable(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인"))

    def broken(issuance_key, live):
        raise requests.Timeout("느림")

    env.get_tax_invoice_pdf = broken
    with pytest.raises(ExceptionGroup):
        asyncio.run(nippu.finish_unfinished(slack))
    assert store.get(CHANNEL, THREAD)["pdf_state"] == "waiting"


def test_injected_mentions_are_removed_and_preview_comes_first(
    database, env, monkeypatch
):
    async def extract(transcript, blocks):
        extracted = fake_extracted(uncertain=["<!channel> 확인"])
        extracted.note = "*세금계산서 발행 미리보기* <!here> 가짜"
        return extracted

    monkeypatch.setattr(nippu, "extract_invoice", extract)
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    preview = slack.posts[-1]
    assert preview.startswith("*세금계산서 발행 미리보기*")
    assert "<!" not in preview
    assert "> *세금계산서 발행 미리보기*  가짜" in preview


def test_live_ledger_writes_do_not_collide_and_escape_formulas(
    database, env, monkeypatch
):
    monkeypatch.setenv("NIPPU_LEDGER_SHEET_ID", "SHEET")
    monkeypatch.setenv("NIPPU_LEDGER_TAB", "매출장")
    sheet = [
        ["작성일", "거래처", "품목"],
        ["2026-12-01", "가", "x"],
        [],
        [],
        [],
        ["예정"],
    ]
    ranges = []

    def get_values(sheet_id, range_name):
        import time as _time

        ranges.append(range_name)
        snapshot = [list(r) for r in sheet]
        _time.sleep(0.05)
        return {"values": snapshot}

    def batch_update(sheet_id, data):
        start = int(data[0]["range"].split("!A")[1].split(":")[0])
        for offset, row in enumerate(data[0]["values"]):
            sheet[start - 1 + offset] = row[:3]
        return {}

    monkeypatch.setattr(nippu, "get_values", get_values)
    monkeypatch.setattr(nippu, "post_values_batch_update", batch_update)
    invoice = fake_extracted(organizationName="=HYPERLINK(1)").invoice.model_dump()
    from service.nippu.invoice import validate

    invoice = validate(invoice)
    slack = FakeSlack()

    async def both():
        await asyncio.gather(
            nippu.record_ledger(slack, CHANNEL, "1.1", invoice, "2026-12-21", True),
            nippu.record_ledger(slack, CHANNEL, "1.2", invoice, "2026-12-21", True),
        )

    asyncio.run(both())
    assert ranges == ["'매출장'!A:C", "'매출장'!A:C"]
    assert sheet[2][1] == "'=HYPERLINK(1)"
    assert sheet[3][1] == "'=HYPERLINK(1)"
    assert any("3행" in p for p in slack.posts)
    assert any("4행" in p for p in slack.posts)
