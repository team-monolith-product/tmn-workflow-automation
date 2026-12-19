from decimal import Decimal
from unittest.mock import Mock

import psycopg
import pytest

from revenue_fixture import normalized_rows
from scripts import sync_revenue_ledger as batch
from service.db import connect, fetch_all
from service.knowledge.query import run_query
from service.revenue.query import dashboard_data


def transactions():
    with connect(read_only=True) as conn:
        return fetch_all(
            conn, "SELECT * FROM revenue_transactions ORDER BY year, customer, status"
        )


def test_replace_is_idempotent_and_reflects_deletions(revenue_database):
    rows, _ = normalized_rows()
    with connect() as conn:
        batch.replace_rows(conn, rows)
    assert len(transactions()) == 5
    replacement = [dict(rows[0], amount=Decimal("0.123456")), rows[0]]
    for _ in range(2):
        with connect() as conn:
            batch.replace_rows(conn, replacement)
        assert sorted(r["amount"] for r in transactions()) == [
            Decimal("0.123456"),
            Decimal(1000000),
        ]


def test_failed_insert_rolls_back_delete_and_retains_previous_snapshot(
    revenue_database,
):
    before = transactions()
    rows, _ = normalized_rows()
    rows[-1]["status"] = "invalid"
    with pytest.raises(psycopg.errors.CheckViolation):
        with connect() as conn:
            batch.replace_rows(conn, rows)
    assert transactions() == before


def test_readers_keep_old_snapshot_until_commit(revenue_database):
    rows, _ = normalized_rows()
    with connect() as conn:
        batch.replace_rows(conn, rows[:1])
        assert len(transactions()) == 5
    assert len(transactions()) == 1


def test_batch_crm_failure_leaves_database_unchanged(revenue_database, monkeypatch):
    before = transactions()
    notify = Mock()
    monkeypatch.setattr(batch, "notify", notify)

    def failed_collection():
        raise RuntimeError("CRM unavailable")

    monkeypatch.setattr(batch, "collect_rows", failed_collection)
    with pytest.raises(RuntimeError, match="CRM unavailable"):
        batch.main()
    assert transactions() == before
    assert "동기화 실패" in notify.call_args.args[0]
    assert "RuntimeError: CRM unavailable" in notify.call_args.args[0]


def test_batch_success_replaces_rows_and_dry_run_does_not(
    revenue_database, monkeypatch
):
    rows, _ = normalized_rows()
    notify = Mock()
    monkeypatch.setattr(batch, "notify", notify)
    monkeypatch.setattr(batch, "collect_rows", lambda: (rows[:1], []))
    batch.main(dry_run=True)
    assert len(transactions()) == 5
    notify.assert_not_called()
    batch.main()
    assert len(transactions()) == 1
    report = notify.call_args.args[0]
    assert report.startswith("매출장 반영 ")
    assert "2025 발행 0.01억 (-1,000,000원 · -1건)" in report
    assert (
        "2026 발행 0.00억 (-1,500,000원 · -2건) · 예정 0.00억 (-300,000원 · -1건)"
        in report
    )


def test_dashboard_and_query_knowledge_share_amount_and_year_basis(revenue_database):
    data = dashboard_data(2025)
    assert data["totals"]["issued"] == 2000000
    assert data["monthly"] == [
        {"month": 3, "amount": 1000000},
        {"month": 12, "amount": 1000000},
    ]
    assert data["totals"]["planned"] == 0
    assert dashboard_data(2026)["totals"]["planned"] == 300000
    text = run_query(
        "SELECT sum(amount) AS amount FROM revenue_transactions WHERE year=2025 AND status='issued'",
        "test@example.com",
        "mcp",
    )
    assert "2000000" in text
    with connect(read_only=True) as conn:
        assert fetch_all(conn, "SELECT actor, tool FROM query_log") == [
            {"actor": "test@example.com", "tool": "mcp"}
        ]
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("DELETE FROM revenue_transactions")


def test_crm_arrays_and_program_amounts_are_preserved_without_multiplying_total(
    revenue_database,
):
    rows, _ = normalized_rows()
    rows[2].update(
        budget_sources=["자체", "정책", "자체"],
        terms=["1학기", "2학기"],
        program_budget=Decimal("10000000.25"),
    )
    with connect() as conn:
        batch.replace_rows(conn, rows)
    data = dashboard_data(2026, "budget_sources")
    assert data["totals"]["issued"] == 1500000
    assert {r["label"]: r["amount"] for r in data["groups"]} == {
        "자체": 1000000,
        "정책": 1000000,
        "미기재": 500000,
    }
    assert data["rows"][0]["program_budget"] == Decimal("10000000.25")


def test_filters_paging_and_query_injection(revenue_database):
    rows, _ = normalized_rows()
    with connect() as conn:
        batch.replace_rows(
            conn,
            [dict(rows[0], item=f"item-{i:03d}", amount=i) for i in range(105)]
            + [rows[-1]],
        )
    page = dashboard_data(2025, page=2)
    assert page["count"] == 105
    assert len(page["rows"]) == 5
    assert {r["item"] for r in page["rows"]} == {f"item-{i:03d}" for i in range(5)}
    assert dashboard_data(2026, status="planned")["count"] == 1
    assert dashboard_data(2025, search="' OR true --")["count"] == 0
    with pytest.raises(ValueError, match="지원하지 않는 조회 조건"):
        dashboard_data(dimension="category); DROP TABLE revenue_transactions;--")
    assert len(transactions()) == 106


def test_empty_database_renders_zero_totals(revenue_database):
    with connect() as conn:
        conn.execute("DELETE FROM revenue_transactions")
    data = dashboard_data()
    assert data["year"] is None
    assert data["rows"] == []
    assert data["totals"]["issued"] == 0


def test_charts_cover_all_rows_and_years_independently_of_detail_page(revenue_database):
    rows, _ = normalized_rows()
    issued = [
        dict(
            rows[2],
            customer=f"customer-{i:03d}",
            amount=Decimal(i + 1),
            category="구독",
            subcategory="연간",
            budget_sources=["자체", "자체", "정책"],
        )
        for i in range(105)
    ]
    with connect() as conn:
        batch.replace_rows(conn, issued + rows[:2] + [rows[-1]])
    data = dashboard_data(2026, page=2, search="customer-000")
    assert len(data["rows"]) == 1
    assert data["totals"]["count"] == 105
    assert len(data["charts"]["customers"]) == 105
    assert sum(r["amount"] for r in data["charts"]["customers"]) == 5565
    assert {r["year"] for r in data["charts"]["monthly"]} == {2025, 2026}
    group = next(r for r in data["charts"]["groups"] if r["year"] == 2026)
    assert group["amount"] == 5565
    assert group["count"] == 105
    assert group["matched"] == 1
    assert data["charts"]["subgroups"][0]["amount"] == 1
    assert sum(r["count"] for r in data["charts"]["sizes"]) == 105
    assert data["charts"]["size_stats"]["median"] == 53
    assert data["totals"]["planned_count"] == 1
    budget = dashboard_data(2026, "budget_sources", bucket="自체")
    assert budget["count"] == 0
    budget = dashboard_data(2026, "budget_sources", bucket="자체", page=2)
    assert budget["count"] == 105
    assert len(budget["rows"]) == 5
    assert {r["amount"] for r in budget["charts"]["groups"] if r["year"] == 2026} == {
        5565
    }


def test_chart_bins_and_drill_filters_keep_negative_zero_and_precise_amounts(
    revenue_database,
):
    rows, _ = normalized_rows()
    amounts = [
        Decimal("-0.123456789"),
        Decimal(0),
        Decimal(1000000),
        Decimal(5000000),
        Decimal(10000000),
        Decimal(50000000),
        Decimal(100000000),
    ]
    with connect() as conn:
        batch.replace_rows(
            conn,
            [
                dict(rows[2], amount=a, category="구독", subcategory="연간")
                for a in amounts
            ],
        )
    data = dashboard_data(2026, bucket="구독", subcategory="연간")
    assert data["count"] == 7
    assert data["rows"][-1]["amount"] == amounts[0]
    assert [r["bin"] for r in data["charts"]["sizes"]] == list(range(7))
    assert data["charts"]["sizes"][0]["amount"] == amounts[0]
    assert dashboard_data(2026, bucket="구독", subcategory="월간")["count"] == 0
    assert dashboard_data(2026, bucket="' OR true --")["count"] == 0
    assert dashboard_data(2026, "school_level", bucket="미기재")["count"] == 7
    assert dashboard_data(2026, "budget_sources", bucket="미기재")["count"] == 7
