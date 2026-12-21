"""니뿌봇 발행 흐름을 실제 Postgres 에 돌려보는 테스트 (슬랙·볼타·LLM 은 가짜)

NIPPU_TEST_DATABASE_URL 이 없으면 건너뜁니다. 테스트마다 스키마를 새로 만들어
009 마이그레이션을 적용하고, 끝나면 지웁니다. 값은 전부 가짜입니다.
"""

import asyncio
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
                        / "migrations/knowledge/009_nippu_invoice.sql"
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


def mention(user: str, text: str, ts: str) -> dict:
    return {
        "channel": CHANNEL,
        "thread_ts": THREAD,
        "ts": ts,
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

    run(slack, mention(OTHER, "승인", "100.2"))
    assert "만 할 수 있어요" in slack.posts[-1]
    assert env.issued == []

    run(slack, mention(ADMIN, "승인", "100.3"))
    assert len(env.issued) == 1
    issued = env.issued[0]
    assert issued["live"] is False
    assert issued["spec"]["supplied"]["managers"] == [{"email": "test@example.com"}]
    row = store.get(CHANNEL, THREAD)
    assert row["status"] == "done"
    assert row["nts_transaction_id"] == "NTS-1"
    assert any("국세청 전송 완료" in p for p in slack.posts)
    assert any("연습 모드라 매출장에는 적지 않았어요" in p for p in slack.posts)

    # 같은 스레드 재승인 → 다시 발행하지 않는다
    run(slack, mention(ADMIN, "승인", "100.4"))
    assert len(env.issued) == 1
    assert "이미 발행했어요" in slack.posts[-1]


def test_claim_lets_only_one_approval_through(database, env):
    store.save_pending(CHANNEL, THREAD, {"identificationNumber": "1", "total": 1})
    claims = [
        store.claim_for_issue(CHANNEL, THREAD, f"ref-{i}", False, date(2026, 12, 21))
        for i in range(2)
    ]
    assert claims[0] is not None
    assert claims[1] is None
    # 발행에 들어간 스레드는 새 요청으로 덮이지 않는다
    assert (
        store.save_pending(CHANNEL, THREAD, {"identificationNumber": "2", "total": 2})
        is None
    )


def test_reject_then_request_again(database, env):
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "반려", "100.2"))
    assert store.get(CHANNEL, THREAD)["status"] == "cancelled"
    run(slack, mention(OTHER, "다시 봐 주세요", "100.3"))
    assert store.get(CHANNEL, THREAD)["status"] == "pending"
    assert env.issued == []


def test_bolta_refusal_returns_to_pending(database, env):
    env.issue_result = (400, {"code": "INVALID_REQUEST"})
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인", "100.2"))
    row = store.get(CHANNEL, THREAD)
    assert row["status"] == "pending"
    assert row["client_reference_id"] is None
    assert "거절" in slack.posts[-1]


def test_lost_response_is_not_resent_until_status_check(database, env):
    env.issue_result = requests.ConnectionError("끊김")
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인", "100.2"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"
    assert "다시 보내지 않았어요" in slack.posts[-1]

    run(slack, mention(ADMIN, "승인", "100.3"))
    assert len(env.issued) == 1
    run(slack, mention(OTHER, "상태", "100.4"))
    assert store.get(CHANNEL, THREAD)["status"] == "unknown"

    run(slack, mention(ADMIN, "상태", "100.5"))
    assert store.get(CHANNEL, THREAD)["status"] == "done"
    assert len(env.issued) == 1


def test_waits_for_nts_then_scheduler_finishes(database, env):
    env.nts = None
    slack = FakeSlack()
    run(slack, mention(OTHER, "", THREAD))
    run(slack, mention(ADMIN, "승인", "100.2"))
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
    run(slack, mention(ADMIN, "승인", "100.2"))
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
    run(slack, mention(ADMIN, "승인", "100.2"))
    asyncio.run(nippu.finish_unfinished(slack))
    assert slack.uploads == ["a.pdf"]
    assert store.get(CHANNEL, THREAD)["pdf_state"] == "posted"
