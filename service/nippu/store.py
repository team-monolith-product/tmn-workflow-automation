from datetime import date, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from service.db import connect, fetch_all, fetch_one

DUPLICATE_WINDOW = timedelta(days=60)
FINISH_WINDOW = timedelta(days=14)


def get(channel_id: str, thread_ts: str) -> dict[str, Any] | None:
    with connect() as conn:
        return fetch_one(
            conn,
            "SELECT * FROM nippu_invoice WHERE channel_id = %s AND thread_ts = %s",
            (channel_id, thread_ts),
        )


def save_pending(
    channel_id: str, thread_ts: str, invoice: dict, live: bool
) -> dict[str, Any] | None:
    with connect() as conn:
        return fetch_one(
            conn,
            """
            INSERT INTO nippu_invoice
                (channel_id, thread_ts, status, invoice, live,
                 identification_number, total)
            VALUES (%(channel_id)s, %(thread_ts)s, 'pending', %(invoice)s, %(live)s,
                    %(brn)s, %(total)s)
            ON CONFLICT (channel_id, thread_ts) DO UPDATE
               SET status = 'pending',
                   invoice = EXCLUDED.invoice,
                   live = EXCLUDED.live,
                   identification_number = EXCLUDED.identification_number,
                   total = EXCLUDED.total,
                   revision = nippu_invoice.revision + 1,
                   preview_ts = NULL,
                   updated_at = now()
             WHERE nippu_invoice.status IN ('pending', 'cancelled')
            RETURNING *
            """,
            {
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "invoice": Jsonb(invoice),
                "live": live,
                "brn": invoice["identificationNumber"],
                "total": invoice["total"],
            },
        )


def set_preview(
    channel_id: str, thread_ts: str, revision: int, preview_ts: str
) -> bool:
    with connect() as conn:
        row = fetch_one(
            conn,
            """
            UPDATE nippu_invoice SET preview_ts = %s, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s
               AND status = 'pending' AND revision = %s
            RETURNING 1 AS updated
            """,
            (preview_ts, channel_id, thread_ts, revision),
        )
    return row is not None


def cancel(channel_id: str, thread_ts: str) -> dict[str, Any] | None:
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
    approval_ts: str,
    today: date,
) -> dict[str, Any] | None:
    with connect() as conn:
        return fetch_one(
            conn,
            """
            UPDATE nippu_invoice
               SET status = 'issuing', client_reference_id = %(reference)s,
                   issue_date = COALESCE((invoice->>'date')::date, %(today)s),
                   updated_at = now()
             WHERE channel_id = %(channel_id)s AND thread_ts = %(thread_ts)s
               AND status = 'pending'
               AND live = %(live)s
               AND preview_ts IS NOT NULL
               AND preview_ts::numeric < %(approval_ts)s::numeric
            RETURNING *
            """,
            {
                "reference": client_reference_id,
                "today": today,
                "channel_id": channel_id,
                "thread_ts": thread_ts,
                "live": live,
                "approval_ts": approval_ts,
            },
        )


def release_to_pending(channel_id: str, thread_ts: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE nippu_invoice
               SET status = 'pending', client_reference_id = NULL,
                   issue_date = NULL, updated_at = now()
             WHERE channel_id = %s AND thread_ts = %s
               AND status IN ('issuing', 'unknown')
            """,
            (channel_id, thread_ts),
        )


def mark_unknown(channel_id: str, thread_ts: str) -> None:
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
    identification_number: str,
    total: int,
    live: bool,
    channel_id: str,
    thread_ts: str,
) -> dict[str, Any] | None:
    with connect() as conn:
        return fetch_one(
            conn,
            """
            SELECT *, COALESCE(accepted_at, updated_at) AS seen_at
              FROM nippu_invoice
             WHERE identification_number = %s AND total = %s AND live = %s
               AND status <> 'cancelled'
               AND NOT (channel_id = %s AND thread_ts = %s)
               AND COALESCE(accepted_at, updated_at) >= now() - %s
             ORDER BY seen_at DESC
             LIMIT 1
            """,
            (
                identification_number,
                total,
                live,
                channel_id,
                thread_ts,
                DUPLICATE_WINDOW,
            ),
        )


def list_unfinished() -> list[dict[str, Any]]:
    with connect() as conn:
        return fetch_all(
            conn,
            """
            SELECT * FROM nippu_invoice
             WHERE (status = 'accepted' AND accepted_at >= now() - %s)
                OR (status = 'done' AND pdf_state = 'waiting')
             ORDER BY accepted_at
            """,
            (FINISH_WINDOW,),
        )


def claim_flag(channel_id: str, thread_ts: str, flag: str) -> bool:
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
