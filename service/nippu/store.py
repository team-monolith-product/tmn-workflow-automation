"""
니뿌봇 세금계산서 발행 기록을 읽고 씁니다 (nippu_invoice).

상태를 바꾸는 함수는 모두 "지금 이 상태일 때만" 바꾸는 UPDATE 한 번이고, 바꿨으면
행을, 못 바꿨으면 None 을 돌려줍니다. 승인이 두 번 오거나 마무리 작업이 겹쳐
돌아도 한쪽만 이깁니다 -- 발행은 되돌릴 수 없으니 잠금 대신 DB 가 가릅니다.

psycopg 는 동기라 이벤트 루프에서는 asyncio.to_thread 로 부릅니다.
"""

from datetime import date, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from service.db import connect, fetch_all, fetch_one

# 다시 발행할 수 없는 상태
LOCKED = ("issuing", "unknown", "accepted", "done")
DUPLICATE_WINDOW = timedelta(days=60)


def get(channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    with connect() as conn:
        return fetch_one(
            conn,
            "SELECT * FROM nippu_invoice WHERE channel_id = %s AND thread_ts = %s",
            (channel_id, thread_ts),
        )


def save_pending(
    channel_id: str, thread_ts: str, invoice: dict
) -> dict[str, Any] | None:
    """미리보기를 올린 발행 정보를 승인 대기로 저장합니다.

    대기·반려 중인 스레드면 새 내용으로 덮습니다. 이미 발행에 들어간 스레드는
    건드리지 않고 None 을 돌려줍니다.
    """
    with connect() as conn:
        return fetch_one(
            conn,
            """
            INSERT INTO nippu_invoice
                (channel_id, thread_ts, status, invoice, identification_number, total)
            VALUES (%(channel_id)s, %(thread_ts)s, 'pending', %(invoice)s,
                    %(brn)s, %(total)s)
            ON CONFLICT (channel_id, thread_ts) DO UPDATE
               SET status = 'pending',
                   invoice = EXCLUDED.invoice,
                   identification_number = EXCLUDED.identification_number,
                   total = EXCLUDED.total,
                   updated_at = now()
             WHERE nippu_invoice.status IN ('pending', 'cancelled')
            RETURNING *
            """,
            {
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "invoice": Jsonb(invoice),
                "brn": invoice["identificationNumber"],
                "total": invoice["total"],
            },
        )


def cancel(channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    """승인 대기를 반려합니다. 대기 중이 아니면 None"""
    with connect() as conn:
        return fetch_one(
            conn,
            """
            UPDATE nippu_invoice SET status = 'cancelled', updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND status = 'pending'
            RETURNING *
            """,
            (channel_id, thread_ts),
        )


def claim_for_issue(
    channel_id: str,
    thread_ts: str,
    client_reference_id: str,
    live: bool,
    issue_date: date,
) -> dict[str, Any] | None:
    """승인 대기 건을 발행 중으로 잡습니다. 볼타에 보내기 **전에** 부릅니다.

    Returns:
        잡은 행. 대기 중이 아니면(이미 다른 승인이 잡았거나 반려됨) None
    """
    with connect() as conn:
        return fetch_one(
            conn,
            """
            UPDATE nippu_invoice
               SET status = 'issuing', client_reference_id = %s, live = %s,
                   issue_date = %s, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND status = 'pending'
            RETURNING *
            """,
            (client_reference_id, live, issue_date, channel_id, thread_ts),
        )


def release_to_pending(channel_id: str, thread_ts: str) -> None:
    """볼타가 발행을 거절했을 때 다시 승인할 수 있게 되돌립니다.

    볼타는 한 번 쓴 관리번호를 다시 받지 않으므로 관리번호도 지웁니다.
    """
    with connect() as conn:
        conn.execute(
            """
            UPDATE nippu_invoice
               SET status = 'pending', client_reference_id = NULL, live = NULL,
                   issue_date = NULL, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND status = 'issuing'
            """,
            (channel_id, thread_ts),
        )


def mark_unknown(channel_id: str, thread_ts: str) -> None:
    """볼타 응답을 못 받았다. 발행됐을 수도 있어 다시 보내지 않는다."""
    with connect() as conn:
        conn.execute(
            """
            UPDATE nippu_invoice SET status = 'unknown', updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND status = 'issuing'
            """,
            (channel_id, thread_ts),
        )


def mark_accepted(
    channel_id: str, thread_ts: str, issuance_key: str
) -> dict[str, Any] | None:
    """볼타가 접수했다. issuing 뿐 아니라 unknown 에서도 온다(상태 조회로 찾은 경우)."""
    with connect() as conn:
        return fetch_one(
            conn,
            """
            UPDATE nippu_invoice
               SET status = 'accepted', issuance_key = %s, accepted_at = now(),
                   updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s
               AND status IN ('issuing', 'unknown')
            RETURNING *
            """,
            (issuance_key, channel_id, thread_ts),
        )


def recent_duplicate(
    identification_number: str, total: int, live: bool
) -> dict[str, Any] | None:
    """같은 사업자번호·같은 합계를 최근 60일 안에 (같은 모드로) 발행한 기록"""
    with connect() as conn:
        return fetch_one(
            conn,
            """
            SELECT * FROM nippu_invoice
             WHERE identification_number = %s AND total = %s AND live = %s
               AND status IN ('accepted', 'done')
               AND accepted_at >= now() - %s
             ORDER BY accepted_at DESC
             LIMIT 1
            """,
            (identification_number, total, live, DUPLICATE_WINDOW),
        )


def list_unfinished() -> list[dict[str, Any]]:
    """국세청 승인번호를 기다리거나 PDF 를 아직 못 올린 건"""
    with connect() as conn:
        return fetch_all(
            conn,
            """
            SELECT * FROM nippu_invoice
             WHERE status = 'accepted'
                OR (status = 'done' AND pdf_state = 'waiting')
             ORDER BY accepted_at
            """,
        )


def claim_flag(channel_id: str, thread_ts: str, flag: str) -> bool:
    """마무리 단계(notified·ledger_tried·warned)를 하기 전에 표시합니다.

    Returns:
        bool: 이번에 표시했으면 True. 이미 누가 했으면 False
    """
    if flag not in ("notified", "ledger_tried", "warned"):
        raise ValueError(f"모르는 단계: {flag}")
    with connect() as conn:
        row = fetch_one(
            conn,
            f"""
            UPDATE nippu_invoice SET {flag} = TRUE, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND NOT {flag}
            RETURNING 1 AS claimed
            """,
            (channel_id, thread_ts),
        )
    return row is not None


def claim_pdf(channel_id: str, thread_ts: str) -> bool:
    """PDF 올리기를 맡습니다. 기다리는 중일 때만 True"""
    with connect() as conn:
        row = fetch_one(
            conn,
            """
            UPDATE nippu_invoice SET pdf_state = 'uploading', updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND pdf_state = 'waiting'
            RETURNING 1 AS claimed
            """,
            (channel_id, thread_ts),
        )
    return row is not None


def set_pdf_state(channel_id: str, thread_ts: str, state: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE nippu_invoice SET pdf_state = %s, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s
            """,
            (state, channel_id, thread_ts),
        )


def mark_done(channel_id: str, thread_ts: str, nts_transaction_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE nippu_invoice
               SET status = 'done', nts_transaction_id = %s, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s AND status = 'accepted'
            """,
            (nts_transaction_id, channel_id, thread_ts),
        )


def import_issued(record: dict[str, Any]) -> bool:
    """하영님 PC 의 invoice_issued.jsonl 한 줄을 발행 끝난 기록으로 넣습니다.

    같은 스레드가 이미 있으면 건드리지 않습니다. 옮긴 뒤 그 스레드에서 다시
    발행되지 않게 하고, 60일 중복 경고가 이어지게 하는 것이 목적입니다.

    Returns:
        bool: 새로 넣었으면 True
    """
    channel_id, thread_ts = record["thread"].split(":", 1)
    with connect() as conn:
        row = fetch_one(
            conn,
            """
            INSERT INTO nippu_invoice
                (channel_id, thread_ts, status, invoice, live, client_reference_id,
                 issuance_key, issue_date, identification_number, total,
                 notified, ledger_tried, pdf_state, accepted_at, created_at)
            VALUES (%(channel_id)s, %(thread_ts)s, 'done', %(invoice)s, %(live)s,
                    %(ref)s, %(issuanceKey)s, %(date)s, %(identificationNumber)s,
                    %(total)s, TRUE, TRUE, 'posted', to_timestamp(%(ts)s),
                    to_timestamp(%(ts)s))
            ON CONFLICT (channel_id, thread_ts) DO NOTHING
            RETURNING 1 AS inserted
            """,
            {
                **record,
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "invoice": Jsonb(
                    {
                        "organizationName": record["organizationName"],
                        "itemName": record["itemName"],
                        "total": record["total"],
                        "imported": True,
                    }
                ),
            },
        )
    return row is not None
