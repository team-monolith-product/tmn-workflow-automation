import copy
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from service.revenue.normalize import normalize_rows

HEADER = [
    "계산서 발행일자",
    "거래처",
    "품목명",
    "수량",
    "단가",
    "공급가액",
    "세액",
    "합계",
    "분류",
]
HEADER_2026 = HEADER + ["세부분류", "비고"]

TABS = {"25년 매출장": 2025, "26년 매출장(신)": 2026}

MASTER_ROWS = [
    ["대분류", "", "세부 목록"],
    ["", "", "1. 코들 라이선스", "2. 해커톤(짓다)"],
    ["1. 코들 라이선스", "", "학교 판매(초·중·고)", "학교"],
    ["2. 해커톤(짓다)", "", "대학", "대학"],
    ["3. 콘텐츠"],
    ["4. 플랫폼 제공 개발"],
    ["5. 연수용역"],
    ["6. 교육용역"],
    ["8. 글로벌"],
    ["9. 기타"],
]


def sheet_response() -> dict:
    return {
        "valueRanges": [
            {
                "values": [
                    HEADER,
                    [
                        "2025-03-02",
                        "호서고등학교",
                        "코들 Basic+",
                        1,
                        1_000_000,
                        1_000_000,
                        100_000,
                        1_100_000,
                        "고등",
                    ],
                    [
                        "2024-12-30",
                        "금성출판사",
                        "AIDT 수익쉐어",
                        1,
                        1_000_000,
                        1_000_000,
                        100_000,
                        1_100_000,
                        "고등",
                    ],
                    ["", "", "", "", "", 0, 0, 0],
                ],
            },
            {
                "values": [
                    HEADER_2026,
                    [
                        "2026-01-05",
                        "도담고등학교",
                        "코들 Pro",
                        200,
                        5_000,
                        1_000_000,
                        100_000,
                        1_100_000,
                        "1. 코들 라이선스",
                        "학교 판매(초·중·고)",
                        "1학기",
                    ],
                    [
                        "2026-02-01",
                        "고려대학교 산학협력단",
                        "해커톤",
                        1,
                        500_000,
                        500_000,
                        50_000,
                        550_000,
                        "2. 해커톤(짓다)",
                        "대학",
                        "",
                    ],
                    [
                        "예정",
                        "금성출판사",
                        "26-1학기 AIDT",
                        "",
                        "",
                        300_000,
                        30_000,
                        330_000,
                        "1. 코들 라이선스",
                        "학교 판매(초·중·고)",
                        "",
                    ],
                ],
            },
            {"values": copy.deepcopy(MASTER_ROWS)},
        ],
    }


def normalized_rows(response: dict | None = None) -> tuple[list[dict], list[str]]:
    return normalize_rows(response or sheet_response(), TABS)


@pytest.fixture
def revenue_database(monkeypatch):
    from scripts.sync_revenue_ledger import replace_rows
    from service.db import connect

    dsn = os.environ.get("REVENUE_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("REVENUE_TEST_DATABASE_URL이 필요합니다")
    schema = "revenue_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        test_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
        monkeypatch.setenv("KNOWLEDGE_DATABASE_URL", test_dsn)
        try:
            with connect() as conn:
                conn.execute(
                    (
                        Path(__file__).resolve().parents[1]
                        / "migrations/knowledge/006_revenue_transactions.sql"
                    ).read_text()
                )
                conn.execute(
                    "CREATE TABLE query_log (actor text, tool text, query text, filters jsonb, latency_ms int)"
                )
                rows, _ = normalized_rows()
                replace_rows(conn, rows)
            yield test_dsn
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )
