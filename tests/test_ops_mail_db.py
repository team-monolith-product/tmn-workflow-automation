"""ops@ 메일 store 의 SQL 을 실제 Postgres 에 돌려보는 테스트

OPS_MAIL_TEST_DATABASE_URL 이 없으면 건너뜁니다. 테스트마다 스키마를 새로 만들어
ops 메일 마이그레이션을 적용하고, 끝나면 지웁니다. 앱은 superuser 가 아닌 롤로
붙습니다. superuser 는 행 보안을 지나쳐서, 그 롤로 붙어야 비공개 행이 가려지는지
볼 수 있습니다.
"""

import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from ops_mail_fakes import EASYS_CHANNEL, FakeSlack, raw_mail
from service.db import connect, fetch_all
from service.knowledge import query
from service.ops_mail import inbound, store

CHANNEL = "C_OPS"


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("OPS_MAIL_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("OPS_MAIL_TEST_DATABASE_URL이 필요합니다")
    schema = "ops_mail_test_" + uuid4().hex
    role = sql.Identifier(schema + "_app")
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'app'").format(role))
        options = f"-c search_path={schema}"
        try:
            monkeypatch.setenv(
                "KNOWLEDGE_DATABASE_URL", make_conninfo(dsn, options=options)
            )
            migrations = Path(__file__).resolve().parents[1] / "migrations/knowledge"
            with connect() as conn:
                for name in (
                    "007_ops_mail.sql",
                    "011_ops_mail_s3_key.sql",
                    "012_ops_mail_private.sql",
                ):
                    conn.execute((migrations / name).read_text())
            for grant in (
                "GRANT USAGE ON SCHEMA {} TO {}",
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}",
                "GRANT USAGE ON ALL SEQUENCES IN SCHEMA {} TO {}",
            ):
                admin.execute(sql.SQL(grant).format(sql.Identifier(schema), role))
            monkeypatch.setenv(
                "KNOWLEDGE_DATABASE_URL",
                make_conninfo(
                    dsn, user=schema + "_app", password="app", options=options
                ),
            )
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )
            admin.execute(sql.SQL("DROP ROLE {}").format(role))


def _age_claim(s3_key: str, interval: str) -> None:
    """맡은 시각을 과거로 돌립니다."""
    with connect() as conn:
        conn.execute(
            "UPDATE ops_mail_inbox SET claimed_at = now() - %s::interval"
            " WHERE s3_key = %s",
            (interval, s3_key),
        )


def _row(ses_message_id: str, **overrides) -> store.OpsMailRow:
    values = {
        "direction": "in",
        "message_id": f"<{ses_message_id}@abc.kr>",
        "ses_message_id": ses_message_id,
        "counterpart": "office@abc.kr",
        "from_address": "office@abc.kr",
        "to_addresses": ["ops@team-mono.com"],
        "subject": "견적 문의",
        "body_text": "본문",
        "references_ids": [],
        "channel_id": CHANNEL,
        "sent_by": None,
        "private": False,
    }
    return store.OpsMailRow(**{**values, **overrides})


def test_원본은_자리를_잡은_동안_다시_맡지_못하고_횟수를_다_쓰면_멈춘다(database):
    # When : 처음 맡고, 바로 다시 맡으려 하고, 자리를 잡은 지 오래된 뒤 다시 맡으면
    first = store.claim("ops/m1")
    during_lease = store.claim("ops/m1")
    attempts = [first]
    for _ in range(3):
        _age_claim("ops/m1", "1 hour")
        attempts.append(store.claim("ops/m1"))

    # Then : 자리를 잡은 동안은 못 맡고, 세 번까지만 맡는다
    assert during_lease is None
    assert attempts == [1, 2, 3, None]
    assert store.settled(["ops/m1", "ops/other"]) == {"ops/m1"}


def test_끝낸_원본은_다시_맡지_않고_메일_기록과_끝_표시가_함께_남는다(database):
    store.claim("ops/m1")

    # When : 처리를 끝내고 나서 시간이 지나 다시 맡으려 하면
    store.finish(_row("m1"), "ops/m1")
    _age_claim("ops/m1", "1 hour")

    # Then : 다시 맡지 않는다
    assert store.claim("ops/m1") is None
    with connect() as conn:
        assert len(fetch_all(conn, "SELECT * FROM ops_mail_message")) == 1


def test_끝내기가_실패하면_메일_기록도_남지_않는다(database, monkeypatch):
    store.claim("ops/m1")
    # 메일 기록은 들어간 뒤, 끝 표시가 실패하게 한다
    monkeypatch.setattr(
        store, "FINISH", "UPDATE ops_mail_inbox SET nope = 1 WHERE s3_key = %s"
    )

    # When : 끝내기의 두 번째 단계가 실패하면
    with pytest.raises(psycopg.errors.UndefinedColumn):
        store.finish(_row("m1"), "ops/m1")

    # Then : 먼저 넣은 메일 기록도 함께 되돌아가, 다시 맡을 때 중복으로 남지 않는다
    assert store.settled(["ops/m1"]) == set()
    with connect() as conn:
        assert fetch_all(conn, "SELECT * FROM ops_mail_message") == []


def test_포기한_원본은_한_번만_알리고_다시_맡지_않는다(database):
    for ses_id in ("tried", "running"):
        store.claim(f"ops/{ses_id}")
    # 세 번 맡아 끝내지 못한 원본
    for _ in range(2):
        _age_claim("ops/tried", "1 hour")
        store.claim("ops/tried")
    store.fail("ops/tried", "ValueError: 깨진 MIME")
    _age_claim("ops/tried", "1 hour")
    # 한 번만 맡고 오래 지난 원본은 횟수가 남아 정리 작업이 다시 맡는다
    _age_claim("ops/running", "2 days")

    # When : 포기한 원본을 찾고, 알렸다고 표시한 뒤 다시 찾으면
    given_up = store.given_up()
    for row in given_up:
        store.mark_alerted(row["s3_key"])

    # Then : 횟수를 다 쓴 원본만 이유와 함께 한 번 나오고, 알린 원본은 정리 작업이
    #        거르며 누가 다시 불러도 맡지 못한다
    assert [(r["s3_key"], r["last_error"]) for r in given_up] == [
        ("ops/tried", "ValueError: 깨진 MIME")
    ]
    assert store.given_up() == []
    assert store.settled(["ops/tried", "ops/running"]) == {"ops/tried"}
    assert store.claim("ops/tried") is None
    assert store.claim("ops/running") == 2


def test_한_메일이_두_주소로_오면_원본마다_따로_맡고_채널마다_남긴다(database):
    # When : 같은 SES 메시지 ID 의 원본이 ops 와 easys 에 들어와 ops 쪽을 먼저 끝내면
    ops = store.claim("ops/x")
    easys = store.claim("easys/x")
    store.finish(_row("x"), "ops/x")
    after_ops = store.settled(["ops/x", "easys/x"])
    store.finish(_row("x", channel_id=EASYS_CHANNEL), "easys/x")

    # Then : 둘 다 처음 맡고, 끝낸 원본만 끝난 것으로 쳐서 다른 쪽은 정리 작업이
    #        다시 맡을 수 있으며, 두 채널에 메일 기록이 하나씩 남는다
    assert (ops, easys) == (1, 1)
    assert after_ops == {"ops/x"}
    with connect() as conn:
        rows = fetch_all(conn, "SELECT channel_id FROM ops_mail_message ORDER BY 1")
    assert [row["channel_id"] for row in rows] == [EASYS_CHANNEL, CHANNEL]


def test_한_메일이_두_주소로_오면_두_채널에_다_올리고_둘_다_끝낸다(
    database, monkeypatch
):
    posted = []

    class _Slack(FakeSlack):
        async def chat_postMessage(self, **kwargs):
            posted.append(kwargs["channel"])
            return await super().chat_postMessage(**kwargs)

    monkeypatch.setenv("OPS_MAIL_SLACK_CHANNEL_ID", CHANNEL)
    monkeypatch.setenv("EASYS_MAIL_SLACK_CHANNEL_ID", EASYS_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setattr(inbound, "AsyncWebClient", _Slack)
    monkeypatch.setattr(inbound, "get_object", lambda bucket, key: raw_mail())

    # When : SES 가 같은 메시지 ID 로 ops/ 와 easys/ 에 원본을 하나씩 넣으면
    asyncio.run(inbound.process_object("bucket", "ops/x"))
    asyncio.run(inbound.process_object("bucket", "easys/x"))

    # Then : 두 채널에 모두 올리고, 두 원본 모두 끝나 정리 작업이 다시 맡지 않는다
    assert set(posted) == {CHANNEL, EASYS_CHANNEL}
    assert store.settled(["ops/x", "easys/x"]) == {"ops/x", "easys/x"}


def test_같은_채널에_같은_메일을_다시_남겨도_한_번만_남는다(database):
    # When : 같은 SES 메시지 ID 의 메일을 같은 채널에 두 번 남기면
    store.insert(_row("x"))
    store.insert(_row("x"))

    # Then : 한 행만 남는다
    with connect() as conn:
        assert len(fetch_all(conn, "SELECT * FROM ops_mail_message")) == 1


def test_답장은_그_상대에게서_마지막으로_받은_사람이_쓴_메일에_건다(database):
    store.claim_thread(CHANNEL, "office@abc.kr", "ts-office", private=False)
    store.insert(_row("in-1", references_ids=["<m0@abc.kr>"]))
    # 그 뒤에 채널에서 여럿에게 보낸 새 메일과, 상대의 부재중 자동응답
    store.insert(
        _row(
            "out-1",
            direction="out",
            message_id="<ours@team-mono.com>",
            subject="11월 소식",
            sent_by="U1",
        ),
    )
    store.insert(_row("auto-1", subject="부재중", auto_reply=True))

    # When : 상대방 스레드의 답장 대상을 찾으면
    target = store.reply_target(CHANNEL, "ts-office")

    # Then : 보낸 메일과 자동응답은 건너뛰고 사람이 보낸 마지막 메일에 건다
    assert target == store.ReplyTarget(
        counterpart="office@abc.kr",
        mail=store.RepliedMail(
            subject="견적 문의",
            message_id="<in-1@abc.kr>",
            references_ids=["<m0@abc.kr>"],
        ),
    )


def test_나중에_다시_처리된_옛_메일보다_실제로_최근에_온_메일에_건다(database):
    store.claim_thread(CHANNEL, "office@abc.kr", "ts-office", private=False)
    store.insert(
        _row(
            "new", subject="Re: 일정", received_at=datetime(2026, 11, 4, 9, tzinfo=UTC)
        ),
    )
    # 먼저 왔지만 처리에 실패했다가 정리 작업이 나중에 다시 넣은 메일
    store.insert(
        _row(
            "old", subject="견적 문의", received_at=datetime(2026, 11, 3, 9, tzinfo=UTC)
        ),
    )

    # When : 상대방 스레드의 답장 대상을 찾으면
    target = store.reply_target(CHANNEL, "ts-office")

    # Then : 넣은 순서가 아니라 우리가 받은 순서로 가장 최근 메일에 건다
    assert target.mail.subject == "Re: 일정"


def test_상대방_스레드인데_받은_메일_기록이_없으면_상대만_돌려준다(database):
    store.claim_thread(CHANNEL, "office@abc.kr", "ts-office", private=False)

    # When : 스레드만 있고 받은 메일 기록이 없는 스레드와, 메일 스레드가 아닌 곳을 찾으면
    target = store.reply_target(CHANNEL, "ts-office")
    other = store.reply_target(CHANNEL, "ts-chat")

    # Then : 상대는 알려주되 답장할 메일은 없고, 메일 스레드가 아니면 None 이다
    assert target == store.ReplyTarget(counterpart="office@abc.kr", mail=None)
    assert other is None


@pytest.mark.parametrize("private", [False, True])
def test_스레드를_먼저_연_쪽이_이긴다(database, private):
    # When : 같은 상대의 스레드를 두 쪽이 차례로 등록하면
    first = store.claim_thread(CHANNEL, "office@abc.kr", "ts-1", private=private)
    second = store.claim_thread(CHANNEL, "office@abc.kr", "ts-2", private=private)

    # Then : 둘 다 먼저 연 스레드를 받는다
    assert first == second == "ts-1"


def _knowledge(monkeypatch, text: str) -> str:
    """지식베이스 질의 도구와 같은 경로로 묻습니다. 질의 기록 표는 이 스키마에 없습니다."""
    monkeypatch.setattr(query, "_log_query", lambda *args: None)
    return query.run_query(text, "tester", "test")


def test_비공개_주소의_메일과_스레드는_앱에는_보이고_지식베이스_질의에는_안_보인다(
    database, monkeypatch
):
    store.insert(_row("ops-1"))
    store.claim("easys/easys-1")
    store.finish(
        _row("easys-1", channel_id=EASYS_CHANNEL, private=True), "easys/easys-1"
    )
    store.claim_thread(CHANNEL, "office@abc.kr", "ts-ops", private=False)
    store.claim_thread(EASYS_CHANNEL, "office@abc.kr", "ts-easys", private=True)

    # When : 앱이 찾고, 지식베이스 질의 도구가 같은 표를 읽으면
    found = store.find_thread(EASYS_CHANNEL, "office@abc.kr")
    messages = _knowledge(monkeypatch, "SELECT channel_id FROM ops_mail_message")
    threads = _knowledge(monkeypatch, "SELECT channel_id FROM ops_mail_thread")

    # Then : 앱은 비공개 스레드를 찾고, 비공개 메일은 본문 없이 남고, 질의에는 ops 행만 보인다
    assert found == "ts-easys"
    with connect() as conn:
        bodies = dict(
            (row["channel_id"], row["body_text"])
            for row in fetch_all(
                conn, "SELECT channel_id, body_text FROM ops_mail_message"
            )
        )
    assert bodies == {CHANNEL: "본문", EASYS_CHANNEL: ""}
    assert CHANNEL in messages
    assert EASYS_CHANNEL not in messages
    assert CHANNEL in threads
    assert EASYS_CHANNEL not in threads


def test_지식베이스_질의는_읽기_전용_트랜잭션을_빠져나가_비공개_행을_풀_수_없다(
    database, monkeypatch
):
    store.insert(_row("ops-1"))
    store.insert(_row("easys-1", channel_id=EASYS_CHANNEL, private=True))

    # When : 질의가 트랜잭션을 끝내고 비공개 표시를 지운 뒤 다시 읽으면
    _knowledge(
        monkeypatch, "SELECT 1; COMMIT; UPDATE ops_mail_message SET private = false"
    )
    result = _knowledge(monkeypatch, "SELECT channel_id FROM ops_mail_message")

    # Then : 공개 행만 나오고 비공개 행은 여전히 나오지 않는다
    assert CHANNEL in result
    assert EASYS_CHANNEL not in result
