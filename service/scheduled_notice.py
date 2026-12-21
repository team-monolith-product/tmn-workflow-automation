from collections.abc import Callable

from service.db import connect, fetch_one


def claim(notice: str, period: str) -> bool:
    with connect() as conn:
        row = fetch_one(
            conn,
            "INSERT INTO scheduled_notice_sent (notice, period) VALUES (%s, %s)"
            " ON CONFLICT DO NOTHING RETURNING notice",
            (notice, period),
        )
    return row is not None


def release(notice: str, period: str) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM scheduled_notice_sent WHERE notice = %s AND period = %s",
            (notice, period),
        )


def send_once(notice: str, period: str, send: Callable[[], object]) -> bool:
    if not claim(notice, period):
        print(f"[{notice}] {period} 이미 보냄")
        return False
    try:
        send()
    except Exception:
        release(notice, period)
        raise
    return True
