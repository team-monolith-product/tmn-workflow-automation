import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from service import scheduled_notice
from service.db import connect, fetch_all


@pytest.fixture
def database(monkeypatch):
    dsn = os.environ.get("NIPPU_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("NIPPU_TEST_DATABASE_URL이 필요합니다")
    schema = "scheduled_notice_test_" + uuid4().hex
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
                        / "migrations/knowledge/009_scheduled_notice.sql"
                    ).read_text()
                )
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def _rows() -> list[tuple[str, str]]:
    with connect() as conn:
        rows = fetch_all(
            conn, "SELECT notice, period FROM scheduled_notice_sent ORDER BY period"
        )
    return [(row["notice"], row["period"]) for row in rows]


def test_claim_is_once_per_notice_and_period(database):
    assert scheduled_notice.claim("monthly_close", "2026-12")
    assert not scheduled_notice.claim("monthly_close", "2026-12")
    assert scheduled_notice.claim("monthly_close", "2027-01")
    assert scheduled_notice.claim("withholding_tax", "2026-12")


def test_send_once_skips_second_run(database):
    sent = []
    assert scheduled_notice.send_once(
        "weekly_settlement", "2026-W51", lambda: sent.append(1)
    )
    assert not scheduled_notice.send_once(
        "weekly_settlement", "2026-W51", lambda: sent.append(2)
    )
    assert sent == [1]
    assert _rows() == [("weekly_settlement", "2026-W51")]


def test_send_once_releases_claim_when_send_fails(database):
    def fail():
        raise RuntimeError("slack down")

    with pytest.raises(RuntimeError, match="slack down"):
        scheduled_notice.send_once("budget_rate", "2026-12:동행", fail)
    assert _rows() == []

    assert scheduled_notice.send_once("budget_rate", "2026-12:동행", lambda: None)
    assert _rows() == [("budget_rate", "2026-12:동행")]
