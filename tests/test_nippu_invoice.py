"""니뿌봇 세금계산서 규칙 테스트 (값은 전부 가짜)"""

import pytest

from service.nippu.invoice import (
    TEST_EMAIL,
    InvoiceError,
    build_issue_spec,
    build_preview,
    find_ledger_target,
    items_of,
    ledger_category,
    ledger_rows,
    split_total,
    validate,
)


def raw_invoice(**overrides) -> dict:
    return {
        "identificationNumber": "123-45-67890",
        "organizationName": "가나중학교",
        "representativeName": "홍길동",
        "address": "서울특별시 어딘가 1",
        "businessType": None,
        "businessItem": None,
        "email": "school@example.com",
        "itemName": "코들 Pro Plan 학교용 / 한 학기, 1명",
        "quantity": 100,
        "unitPrice": None,
        "total": 1_100_000,
        "date": None,
        "uncertain": [],
        **overrides,
    }


def test_split_total_rounds_supply_and_tax_takes_rest():
    assert split_total(1_100_000) == (1_000_000, 100_000)
    supply, tax = split_total(2_010_000)
    assert supply + tax == 2_010_000
    assert supply == round(2_010_000 / 1.1)


def test_validate_normalizes_brn_and_fills_unit_price():
    invoice = validate(raw_invoice())
    assert invoice["identificationNumber"] == "1234567890"
    [item] = items_of(invoice)
    assert (item["supply"], item["tax"], item["unitPrice"]) == (
        1_000_000,
        100_000,
        10_000,
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"identificationNumber": "12345"},
        {"email": "not-an-email"},
        {"total": 0},
        {"organizationName": " "},
        {"date": "2026-13-40"},
    ],
)
def test_validate_rejects_unissuable_values(overrides):
    with pytest.raises(InvoiceError):
        validate(raw_invoice(**overrides))


def test_validate_multiple_items_must_sum_to_total():
    items = [
        {
            "itemName": "코들 AI Plan 학교용 / 한 학기, 1명",
            "quantity": 30,
            "total": 990_000,
        },
        {
            "itemName": "코들 Pro Plan 학교용 / 한 학기, 1명",
            "quantity": 10,
            "total": 550_000,
        },
    ]
    invoice = validate(raw_invoice(items=items, total=1_540_000))
    assert invoice["total"] == 1_540_000
    assert invoice["itemName"].endswith("외 1건")
    with pytest.raises(InvoiceError):
        validate(raw_invoice(items=items, total=1_000_000))
    with pytest.raises(InvoiceError):
        validate(raw_invoice(items=items * 3))


def test_item_without_quantity_becomes_one():
    invoice = validate(
        raw_invoice(
            itemName="짓다 해커톤 프로그램 운영", quantity=None, total=3_300_000
        )
    )
    [item] = items_of(invoice)
    assert (item["quantity"], item["unitPrice"]) == (1, 3_000_000)


def test_issue_spec_hides_customer_email_in_test_mode():
    invoice = validate(raw_invoice())
    supplier = {"identificationNumber": "0000000000"}
    test_spec = build_issue_spec(invoice, "2026-12-21", supplier, live=False)
    live_spec = build_issue_spec(invoice, "2026-12-21", supplier, live=True)
    assert test_spec["supplied"]["managers"] == [{"email": TEST_EMAIL}]
    assert live_spec["supplied"]["managers"] == [{"email": "school@example.com"}]
    assert test_spec["purpose"] == "CLAIM"
    assert test_spec["taxType"] == "TAXABLE"
    assert (
        test_spec["items"][0]["supplyCost"] + test_spec["items"][0]["tax"] == 1_100_000
    )


def test_preview_shows_mode_and_warnings():
    invoice = validate(raw_invoice(uncertain=["이메일 손글씨"]))
    preview = build_preview(invoice, live=False, duplicate_on="2026-12-01")
    assert "연습 모드" in preview
    assert "123-45-67890" in preview
    assert "이메일 손글씨" in preview
    assert "2026-12-01" in preview
    assert "실제 발행" in build_preview(invoice, live=True, duplicate_on=None)


def test_ledger_category_by_item_and_customer():
    assert ledger_category("코들 Pro Plan 학교용", "가나중학교") == (
        "1. 코들 라이선스",
        "학교 판매(초·중·고)",
    )
    assert ledger_category("짓다 해커톤 프로그램 운영", "다라대학교") == (
        "2. 해커톤(짓다)",
        "대학",
    )
    assert ledger_category("AI 캠프 운영", "마바교육청") == (
        "10. AI 캠프(코들)",
        "교육청",
    )
    assert ledger_category("기타 용역", "사아주식회사") == ("", "")


def test_ledger_rows_one_row_per_item():
    rows = ledger_rows(validate(raw_invoice()), "2026-12-21")
    assert rows == [
        [
            "2026-12-21",
            "가나중학교",
            "코들 Pro Plan 학교용 / 한 학기, 1명",
            100,
            10_000,
            1_000_000,
            100_000,
            None,
            "1. 코들 라이선스",
            "학교 판매(초·중·고)",
        ]
    ]


def test_find_ledger_target_uses_blank_rows_above_planned():
    rows = [
        ["작성일", "거래처", "품목"],
        ["2026-12-01", "가", "x"],
        ["2026-12-02", "나", "y"],
        [],
        [],
        [],
        ["예정", "다", "z"],
    ]
    assert find_ledger_target(rows, 2) == 4
    assert find_ledger_target(rows, 3) == 4
    with pytest.raises(InvoiceError):
        find_ledger_target(rows, 4)


def test_find_ledger_target_without_planned_section_appends():
    rows = [["작성일"], ["2026-12-01", "가", "x"]]
    assert find_ledger_target(rows, 2) == 3
