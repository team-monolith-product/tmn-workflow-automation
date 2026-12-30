from datetime import date
from decimal import Decimal

import pytest

from revenue_fixture import (
    HEADER_2026,
    normalized_rows,
    sheet_response,
)
from service.revenue.enrich import customer_key, enrich_rows
from service.revenue.normalize import SPREADSHEET_ID, fetch_rows, number


def test_numeric_preserves_decimals_and_negative_amounts():
    assert number("9,090.123") == Decimal("9090.123")
    assert number("-200.5") == Decimal("-200.5")
    assert number("") is None


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("invalid", "숫자를 읽을 수 없음"),
        ("", "숫자를 읽을 수 없음"),
        ("NaN", "유한수가 아님"),
        ("Infinity", "유한수가 아님"),
    ],
)
def test_required_number_rejects_invalid_values(value, message):
    with pytest.raises(ValueError, match=message):
        number(value, required=True)


def test_rows_keep_fiscal_year_planned_and_old_category_mapping():
    rows, warnings = normalized_rows()
    assert warnings == []
    assert len(rows) == 5
    old = next(
        r for r in rows if r["customer"] == "금성출판사" and r["status"] == "issued"
    )
    assert old["year"] == 2025
    assert old["issued_on"] == date(2024, 12, 30)
    assert old["category"] == "4. 플랫폼 제공 개발"
    new = next(r for r in rows if r["customer"] == "도담고등학교")
    assert new["category"] == "1. 코들 라이선스"
    assert new["subcategory"] == "학교 판매(초·중·고)"
    assert new["note"] == "1학기"
    planned = next(r for r in rows if r["status"] == "planned")
    assert planned["issued_on"] is None
    assert sum(r["amount"] for r in rows if r["status"] == "issued") == 3500000


@pytest.mark.parametrize(
    ("column", "value"), [(0, "2026-02-30"), (0, "3월중"), (0, ""), (5, "합계")]
)
def test_invalid_transaction_reports_source_row(column, value):
    raw = sheet_response()
    raw["valueRanges"][1]["values"][1][column] = value
    with pytest.raises(ValueError, match=r"26년 매출장.*2행"):
        normalized_rows(raw)


def test_duplicates_and_negative_adjustments_are_preserved():
    raw = sheet_response()
    tab = raw["valueRanges"][1]["values"]
    tab.append(list(tab[1]))
    tab.append(
        ["2026-03-01", "반납처", "반납", 1, -100, -100, -10, -110, "1. 코들 라이선스"]
    )
    rows, _ = normalized_rows(raw)
    assert len(rows) == 7
    assert sum(r["customer"] == "도담고등학교" for r in rows) == 2
    assert rows[-1]["amount"] == -100


def test_category_problems_are_warnings():
    raw = sheet_response()
    raw["valueRanges"][0]["values"][1][8] = "새분류"
    raw["valueRanges"][1]["values"][1][9] = "없는 세부"
    rows, warnings = normalized_rows(raw)
    assert rows[0]["category"] == "미분류"
    assert any("없는 조합" in w for w in warnings)


def test_ai_camp_subcategories_in_master_column_l_are_recognized():
    raw = sheet_response()
    master = raw["valueRanges"][-1]["values"]
    master[1] += [""] * (11 - len(master[1])) + ["10. AI 캠프(코들)"]
    master[2] += [""] * (11 - len(master[2])) + ["학교"]
    master.append(["10. AI 캠프(코들)"])
    raw["valueRanges"][1]["values"][1][8:10] = ["10. AI 캠프(코들)", "학교"]

    rows, warnings = normalized_rows(raw)

    assert warnings == []
    assert rows[2]["category"] == "10. AI 캠프(코들)"
    assert rows[2]["subcategory"] == "학교"


@pytest.mark.parametrize("item", ["자산처분", "아이폰 매각"])
def test_legacy_other_category_uses_current_master_number(item):
    raw = sheet_response()
    raw["valueRanges"][0]["values"][1][2] = item
    raw["valueRanges"][0]["values"][1][8] = "기타"

    rows, warnings = normalized_rows(raw)

    assert warnings == []
    assert rows[0]["category"] == "9. 기타"


def test_crm_keeps_all_budgets_and_program_fields(monkeypatch):
    monkeypatch.setattr(
        "service.revenue.enrich.PROGRAM_ALIASES", {"해커톤": "대학  해커톤"}
    )
    rows, _ = normalized_rows()
    warnings = enrich_rows(
        rows,
        [{"school": "도담고등학교", "level": "고등학교", "office": "세종교육청"}],
        [
            {
                "school": "도담고등학교",
                "budget": ["자체예산", "정책예산"],
                "terms": ["1학기", "2학기"],
            }
        ],
        [
            {
                "name": "대학 해커톤",
                "client": "고려대",
                "budget": "1,000.5",
                "our_revenue": 500,
                "stage": "진행",
            }
        ],
    )
    assert warnings == []
    school = next(r for r in rows if r["customer"] == "도담고등학교")
    assert school["budget_sources"] == ["자체예산", "정책예산"]
    assert school["terms"] == ["1학기", "2학기"]
    assert school["edu_office"] == "세종교육청"
    program = next(r for r in rows if "해커톤" in r["item"])
    assert program["program_budget"] == Decimal("1000.5")
    assert program["program_name"] == "대학 해커톤"


def test_ambiguous_school_does_not_pick_an_arbitrary_office():
    rows = [{"customer": "도담고", "item": "코들"}]
    enrich_rows(
        rows,
        [
            {"school": "도담고등학교", "office": "A"},
            {"school": "도담고등학교", "office": "B"},
        ],
        [],
        [],
    )
    assert rows[0]["school_level"] == "고등학교"
    assert rows[0].get("edu_office") is None
    assert customer_key("(주) 가나다") == "가나다"


def test_fetch_failure_propagates(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("invalid range")

    monkeypatch.setattr("service.revenue.normalize.get_spreadsheet_values_batch", fail)
    with pytest.raises(RuntimeError, match="invalid range"):
        fetch_rows()


def test_fetch_normalizes_all_ranges_in_one_request(monkeypatch):
    calls = []

    def fake_batch(spreadsheet_id, ranges, **kwargs):
        calls.append((spreadsheet_id, ranges, kwargs))
        response = sheet_response()
        ledger_25, ledger_26, master = response["valueRanges"]
        ledger_27 = {"values": [HEADER_2026, ledger_26["values"][-1]]}
        return {"valueRanges": [{}, {}, ledger_25, ledger_26, ledger_27, master]}

    monkeypatch.setattr(
        "service.revenue.normalize.get_spreadsheet_values_batch", fake_batch
    )
    rows, warnings = fetch_rows()
    expected, expected_warnings = normalized_rows()
    assert rows == [*expected, {**expected[-1], "year": 2027}]
    assert warnings == expected_warnings
    assert len(calls) == 1
    spreadsheet_id, ranges, options = calls[0]
    assert spreadsheet_id == SPREADSHEET_ID
    assert ranges == [
        "'23년 매출장'!A:K",
        "'24년 매출장'!A:K",
        "'25년 매출장'!A:K",
        "'26년 매출장'!A:K",
        "'27년 매출장'!A:K",
        "'분류마스터'!A:L",
    ]
    assert options == {
        "account": "GOOGLE_SERVICE_ACCOUNT_JSON",
        "value_render_option": "UNFORMATTED_VALUE",
        "date_time_render_option": "FORMATTED_STRING",
    }


def test_incomplete_ranges_fail():
    response = sheet_response()
    response["valueRanges"].pop()
    with pytest.raises(ValueError, match="범위 수"):
        normalized_rows(response)


def test_empty_category_master_fails():
    response = sheet_response()
    response["valueRanges"][-1] = {}
    with pytest.raises(ValueError, match="분류마스터가 비어"):
        normalized_rows(response)
